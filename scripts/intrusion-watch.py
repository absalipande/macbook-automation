#!/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/bin/python3.9
"""Alert via ntfy when someone other than the owner uses the Mac's keyboard/trackpad.

When input resumes after the Mac has been idle (or asleep), and periodically
while it is in use, the built-in camera takes a photo. If the owner's face is
recognised, nothing happens and the photo is deleted. Otherwise an alert with
the photo is pushed to the ntfy topic. If a clearly visible face is very unlike
the owner, the Mac is also locked.

Recognition: YuNet detection (tried upright and rotated 90 degrees both ways,
with the bottom edge padded for cut-off faces), ArcFace (InsightFace w600k_r50)
embeddings compared by cosine similarity with the owner's samples.

Commands:
  watch        run the monitor loop (used by the LaunchAgent)
  enroll       capture the owner's face (sit in front of the Mac); --add keeps existing samples
  check        take a photo now and print who is in it
  learn [jpg]  add your face from photos that wrongly alerted (default: last alert photo);
               --force skips the "looks somewhat like you" safety check
  forget-last  undo the most recent learn
  test         send a test alert with a photo
  snap         have the watcher take a photo now and push it (works over SSH)
  status       one-screen summary (watcher, screen, battery, Tailscale, last alert);
               --settings also prints the settings
  topic        print the ntfy topic

Requires: imagesnap (Homebrew), opencv-python-headless + numpy for this Python,
the OpenCV Zoo YuNet model and InsightFace buffalo_l w600k_r50.onnx in STATE/models.
"""
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import time

os.environ.setdefault('OPENCV_LOG_LEVEL', 'ERROR')  # hide OpenCV's harmless backend warnings

STATE = Path.home() / 'Library/Application Support/intrusion-watch'
LOGS = Path.home() / 'Library/Logs/intrusion-watch'
CONFIG = STATE / 'config.json'
OWNER = STATE / 'owner_arcface.npy'
OWNER_FACES = STATE / 'owner_faces'   # aligned 112px crops, so samples can be rebuilt for a new model
LAST_ALERT = STATE / 'last_alert.json'
SNAP_REQUEST = STATE / 'snap_request'
SNAP_RESULT = STATE / 'snap_result.json'
TAILSCALE = '/Applications/Tailscale.app/Contents/MacOS/Tailscale'
PHOTOS = STATE / 'photos'
MODELS = STATE / 'models'
IMAGESNAP = '/opt/homebrew/bin/imagesnap'
CAMERA = 'MacBook Air Camera'  # explicit, so the iPhone's Continuity Camera is never picked
DEFAULTS = {
    'server': 'https://ntfy.sh',
    'idle_gap_seconds': 60,     # input after this much idle time starts a face check
    'recheck_minutes': 15,      # re-check while in continuous use (0 = off)
    'match': 0.35,              # ArcFace cosine similarity at/above this = owner
    'good_quality': 19,         # ArcFace embedding norm: clear faces ~19-27, blurry/partial ones lower
    'learn_min_quality': 17,    # partial faces look like everyone; never learn them
    'unclear_alert_after': 3,   # consecutive unclear checks (~2 min apart) before a quiet alert
    'auto_lock': True,          # lock the Mac when a clear face scores below lock_below
    'lock_below': 0.12,
    'lock_min_face_px': 90,     # ...and the face is at least this wide (a clear, close face)
    'attempts': 3,              # photos per check before deciding it is not the owner
    'detect_threshold': 0.6,    # YuNet face confidence; lower finds partly out-of-frame faces
    'alert_on_no_face': False,  # False: no face in view -> re-check soon instead of alerting
    'no_face_recheck_seconds': 120,
    'alert_cooldown_seconds': 60,
    'keep_photos': 50,
    'screenshot_with_alert': False, # also push what is on screen (needs Screen Recording permission)
    'followups': 3,                 # after an alert, re-check every followup_seconds this many times
    'followup_seconds': 60,
    'health_check_minutes': 2,      # restart Tailscale if off (warn if that fails); warn if the camera keeps failing
}
POLL = 1.0
# Buttons on alert notifications: they open the iPhone Shortcuts of these names.
ALERT_ACTIONS = ('view, That was me, shortcuts://run-shortcut?name=That%20was%20me; '
                 'view, Lock Mac, shortcuts://run-shortcut?name=Lock%20Mac; '
                 'view, Shut down, shortcuts://run-shortcut?name=Shut%20Down%20Mac')
LEARN_MIN = 0.15  # learn only faces already somewhat like the owner, unless --force
OBSOLETE = ('match_threshold',)  # SFace-era settings
ARCFACE_REF = [[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]]


def log(msg):
    LOGS.mkdir(parents=True, exist_ok=True)
    with open(LOGS / 'intrusion-watch.log', 'a') as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")


def config():
    STATE.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(CONFIG.read_text()) if CONFIG.exists() else {}
    merged = {**DEFAULTS, **{k: v for k, v in cfg.items() if k not in OBSOLETE}}
    merged.setdefault('topic', 'mac-' + secrets.token_urlsafe(24))
    if merged != cfg:
        CONFIG.write_text(json.dumps(merged, indent=2))
        CONFIG.chmod(0o600)
    return merged


def idle_seconds():
    out = subprocess.run(['ioreg', '-c', 'IOHIDSystem', '-d', '4'], capture_output=True, text=True, timeout=10).stdout
    m = re.search(r'"HIDIdleTime" = (\d+)', out)
    return int(m[1]) / 1e9 if m else None


def screen_locked():
    out = subprocess.run(['ioreg', '-n', 'Root', '-d1'], capture_output=True, text=True, timeout=10).stdout
    return '"CGSSessionScreenIsLocked"=Yes' in out


PHOTO_FAILURES = [0]  # consecutive camera failures, for the health check


def take_photo(keep):
    PHOTOS.mkdir(parents=True, exist_ok=True)
    path = PHOTOS / f"{time.strftime('%Y%m%d-%H%M%S')}.jpg"
    try:
        subprocess.run([IMAGESNAP, '-q', '-w', '1.5', '-d', CAMERA, str(path)], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f'photo failed: {exc}')
    for old in sorted(PHOTOS.glob('*.jpg'))[:-keep]:
        old.unlink(missing_ok=True)
    if path.exists() and path.stat().st_size > 0:
        PHOTO_FAILURES[0] = 0
        return path
    PHOTO_FAILURES[0] += 1
    log('photo failed: no image (camera permission?)')
    return None


def screenshot():
    """JPEG of the screen, scaled down, or None (locked screen, no Screen Recording permission)."""
    if screen_locked():
        return None
    path = PHOTOS / f"screen-{time.strftime('%Y%m%d-%H%M%S')}.jpg"
    try:
        subprocess.run(['/usr/sbin/screencapture', '-x', '-t', 'jpg', str(path)], capture_output=True, timeout=20)
        if path.exists() and path.stat().st_size > 0:
            subprocess.run(['/usr/bin/sips', '-Z', '1600', str(path)], capture_output=True, timeout=20)
            return path
    except (OSError, subprocess.TimeoutExpired) as exc:
        log(f'screenshot failed: {exc}')
    log('screenshot failed (Screen Recording permission?)')
    return None


def tailscale_state():
    """'connected', 'stopped', or None when Tailscale is not installed.

    Checks for a Tailscale address (100.64.0.0/10) on a network interface: the Tailscale
    CLI does not answer when run from a LaunchAgent, but the address is always visible.
    """
    if not Path(TAILSCALE).exists():
        return None
    out = subprocess.run(['/sbin/ifconfig'], capture_output=True, text=True, timeout=10).stdout
    for a, b in re.findall(r'inet 100\.(\d+)\.(\d+)\.\d+', out):
        if 64 <= int(a) <= 127:
            return 'connected'
    return 'stopped'


def heal_tailscale():
    """Try to bring Tailscale back: launch the app in the background, then ask it to connect."""
    log('tailscale is off; restarting it')
    subprocess.run(['/usr/bin/open', '-g', '-a', 'Tailscale'], capture_output=True, timeout=30)
    for i in range(12):
        time.sleep(5)
        if tailscale_state() == 'connected':
            log('tailscale reconnected')
            return True
        if i == 1:
            try:
                subprocess.run([TAILSCALE, 'up'], capture_output=True, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                pass
    log('tailscale restart failed')
    return False


class Faces:
    def __init__(self, threshold=0.6):
        import cv2
        import numpy as np
        self.cv2, self.np = cv2, np
        self.det = cv2.FaceDetectorYN.create(str(MODELS / 'face_detection_yunet_2023mar.onnx'), '', (320, 320), threshold)
        self.net = cv2.dnn.readNetFromONNX(str(MODELS / 'w600k_r50.onnx'))
        self.ref = np.array(ARCFACE_REF, dtype=np.float32)

    def embed(self, crop):
        """Unit embedding and its raw norm (a face-quality measure), or (None, 0) if unusable."""
        blob = self.cv2.dnn.blobFromImage(crop, 1 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
        self.net.setInput(blob)
        v = self.net.forward().flatten().astype(self.np.float64)
        n = float(self.np.linalg.norm(v))
        if not self.np.isfinite(n) or n == 0:
            return None, 0.0
        q = 1.0 if (crop.max(axis=2) < 8).mean() > 0.15 else n  # mostly padding: not a real face view
        return (v / n).astype(self.np.float32), q

    def detect(self, path):
        """All faces found in the photo: dicts with emb, crop, det (confidence), size (px)."""
        cv2 = self.cv2
        img = cv2.imread(str(path))
        if img is None:
            return []
        found = []
        for rot in (None, cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE):
            im = img if rot is None else cv2.rotate(img, rot)
            # Faces are often cut off at the bottom (lid tilted back, lying down): pad that edge.
            for pad in (0, im.shape[0] // 3):
                m = cv2.copyMakeBorder(im, 0, pad, 0, 0, cv2.BORDER_CONSTANT, value=0) if pad else im
                h, w = m.shape[:2]
                self.det.setInputSize((w, h))
                _, faces = self.det.detect(m)
                for f in faces if faces is not None else []:
                    pts = f[4:14].reshape(5, 2).astype(self.np.float32)
                    M, _ = cv2.estimateAffinePartial2D(pts, self.ref, method=cv2.LMEDS)
                    if M is None:
                        continue
                    crop = cv2.warpAffine(m, M, (112, 112), borderValue=0)
                    emb, q = self.embed(crop)
                    if emb is None:
                        continue
                    found.append({'emb': emb, 'q': q, 'crop': crop, 'det': float(f[14]), 'size': float(f[2]),
                                  'upright': rot is None and not pad})
        return found

    def score(self, emb, owner):
        return float((owner.astype(self.np.float64) @ emb).max()) if len(owner) else -1.0


def load_owner():
    import numpy as np
    return np.load(OWNER) if OWNER.exists() else np.zeros((0, 512), dtype=np.float32)


def add_owner_samples(faces_found):
    """Append face dicts to the owner set; keep their crops on disk. Returns new sample count."""
    import numpy as np
    import cv2
    OWNER_FACES.mkdir(parents=True, exist_ok=True)
    owner = list(load_owner())
    stamp = time.strftime('%Y%m%d-%H%M%S')
    names = []
    for i, f in enumerate(faces_found):
        name = f'{stamp}-{len(owner) + i}.png'
        cv2.imwrite(str(OWNER_FACES / name), f['crop'])
        names.append(name)
    owner += [f['emb'] for f in faces_found]
    np.save(OWNER, np.array(owner, dtype=np.float32))
    OWNER.chmod(0o600)
    (STATE / 'last_learned.json').write_text(json.dumps({'count': len(faces_found), 'crops': names}))
    return len(owner)


def send(cfg, title, message, photo=None, priority='urgent', attempts=30, actions=False, tags='rotating_light'):
    """Push to ntfy with curl, retrying for a few minutes (network is often down right after wake)."""
    url = f"{cfg['server'].rstrip('/')}/{cfg['topic']}"
    cmd = ['/usr/bin/curl', '-sS', '--fail', '--connect-timeout', '10', '--max-time', '60',
           '-H', f'Title: {title}', '-H', f'Priority: {priority}', '-H', f'Tags: {tags}']
    if actions:
        cmd += ['-H', f'Actions: {ALERT_ACTIONS}']
    if photo:
        cmd += ['-H', f'Filename: {photo.name}', '-H', f'Message: {message}', '-T', str(photo), url]
        body = None
    else:
        cmd += ['--data-binary', '@-', url]  # body from stdin, so text is never read as a file name
        body = message.encode()
    for i in range(attempts):
        try:
            p = subprocess.run(cmd, input=body, capture_output=True, timeout=90)
            if p.returncode == 0:
                log(f'sent: {title} ({"photo" if photo else "no photo"})')
                return True
            err = p.stderr.decode(errors='replace').strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            err = str(exc)
        log(f'send attempt {i + 1} failed: {err}')
        if i + 1 < attempts:
            time.sleep(10)
    return False


def send_async(*args, **kwargs):
    threading.Thread(target=send, args=args, kwargs=kwargs, daemon=True).start()


def identify(faces, owner, cfg):
    """Return (verdict, photo, best score, lock) after up to N photos.

    verdict: 'owner'    a face matched the owner
             'stranger' a clear (good-quality) face that does not match
             'unclear'  only blurry/partial faces, none matching
             'noface'   no face at all
    lock is True when a clear, close face scored below lock_below (very unlike the owner).
    """
    rank = {'noface': 0, 'unclear': 1, 'stranger': 2}
    verdict, kept, kept_rank, best, lock = 'noface', None, -1, -1.0, False
    for _ in range(cfg['attempts']):
        photo = take_photo(cfg['keep_photos'])
        if not photo:
            continue
        found = faces.detect(photo)
        scores = [faces.score(f['emb'], owner) for f in found]
        best = max(scores + [best])
        if any(s >= cfg['match'] for s in scores):
            for p in (photo, kept):  # don't keep photos of the owner
                if p:
                    p.unlink(missing_ok=True)
            return 'owner', None, best, False
        good = [f for f in found if f['q'] >= cfg['good_quality']]
        this = 'stranger' if good else 'unclear' if found else 'noface'
        if this == 'stranger':
            clear = [f for f in good if f['det'] >= 0.85 and f['size'] >= cfg['lock_min_face_px']]
            if clear and max(scores) < cfg['lock_below']:
                lock = True
        verdict = max(verdict, this, key=rank.get)
        if rank[this] > kept_rank:  # keep the most telling photo for the alert
            if kept:
                kept.unlink(missing_ok=True)
            kept, kept_rank = photo, rank[this]
        else:
            photo.unlink(missing_ok=True)
    return verdict, kept, best, lock and verdict == 'stranger'


def describe(verdict, best):
    return {'owner': f'recognised you (score {best:.2f})', 'stranger': f'someone else (score {best:.2f})',
            'unclear': 'a face, but not clear enough to recognise', 'noface': 'no face in view'}[verdict]


def watch():
    cfg = config()
    faces = Faces(cfg['detect_threshold'])
    log('watcher started')
    prev_idle, last_loop, last_check, last_alert = float('inf'), time.time(), 0.0, 0.0
    unclear_streak, followups_left, next_followup = 0, 0, 0.0
    last_health, health_warned = 0.0, set()
    while True:
        try:
            now = time.time()
            if now - last_loop > 10:   # woke from sleep: treat next input as a new session
                prev_idle = float('inf')
            last_loop = now

            # --- photo requested from the iPhone ("snap"): the watcher has camera access, SSH does not
            if SNAP_REQUEST.exists():
                SNAP_REQUEST.unlink(missing_ok=True)
                photo = take_photo(cfg['keep_photos'])
                if photo:
                    found = faces.detect(photo)
                    owner = load_owner()
                    scores = [faces.score(f['emb'], owner) for f in found]
                    best = max(scores, default=-1.0)
                    v = ('owner' if best >= cfg['match'] else 'stranger' if any(f['q'] >= cfg['good_quality'] for f in found)
                         else 'unclear' if found else 'noface')
                    text = f"Taken at {time.strftime('%H:%M:%S')}: {describe(v, best)}."
                    ok = send(cfg, 'Photo from your Mac', text, photo, 'default', attempts=3, tags='camera')
                    SNAP_RESULT.write_text(json.dumps({'ok': ok, 'text': text}))
                else:
                    SNAP_RESULT.write_text(json.dumps({'ok': False, 'text': 'Camera failed to take a photo.'}))
                last_loop = time.time()

            # --- health: Tailscale off or camera failing -> one warning, one all-clear
            if now - last_health > cfg['health_check_minutes'] * 60:
                last_health = now
                problems = {}
                if tailscale_state() == 'stopped' and not heal_tailscale():
                    problems['tailscale'] = ('Tailscale is off on your Mac',
                                             "Your iPhone Shortcuts (Lock, Shut down, That was me) can't reach the Mac. Open Tailscale on the Mac and connect.")
                if PHOTO_FAILURES[0] >= 3:
                    problems['camera'] = ('Mac camera is failing', 'Face checks cannot take photos. Check camera permission for Python in System Settings.')
                for key, (title, text) in problems.items():
                    if key not in health_warned:
                        log(f'health problem: {key}')
                        send_async(cfg, title, text, None, 'high', tags='warning')
                for key in health_warned - problems.keys():
                    log(f'health ok again: {key}')
                    send_async(cfg, f'{"Tailscale" if key == "tailscale" else "Camera"} is working again', 'All good.', None, 'low', tags='white_check_mark')
                health_warned = set(problems)

            idle = idle_seconds()
            if idle is None or not OWNER.exists():
                time.sleep(POLL)
                continue

            # --- follow-ups after an alert: is the person still there?
            if followups_left and now >= next_followup:
                followups_left -= 1
                next_followup = now + cfg['followup_seconds']
                if idle > cfg['followup_seconds']:
                    send_async(cfg, 'No more activity on your Mac', f"Nobody has used it for {int(idle)} s.", None, 'low', tags='zzz')
                    followups_left = 0
                else:
                    verdict, photo, best, lock = identify(faces, load_owner(), cfg)
                    log(f'follow-up: {verdict} (best score {best:.2f})')
                    if verdict == 'owner':
                        send_async(cfg, 'Recognised you at your Mac', f'Follow-up check: {describe(verdict, best)}.', None, 'low', tags='white_check_mark')
                        followups_left = 0
                    else:
                        if lock and cfg['auto_lock']:
                            subprocess.run(['pmset', 'displaysleepnow'])
                        if photo:
                            LAST_ALERT.write_text(json.dumps({'photo': str(photo), 'time': time.strftime('%H:%M:%S')}))
                        left = f' ({followups_left} more checks)' if followups_left else ''
                        send_async(cfg, 'Your Mac is still being used', f'Follow-up: {describe(verdict, best)}{left}.',
                                   photo, 'high', actions=True)
                        if cfg['screenshot_with_alert']:
                            shot = screenshot()
                            if shot:
                                send_async(cfg, "What's on your Mac's screen", 'Screenshot from the follow-up check.', shot, 'default', tags='desktop_computer')
                last_check = last_loop = time.time()

            active = idle < POLL + 1
            new_session = active and prev_idle >= cfg['idle_gap_seconds']
            recheck = active and cfg['recheck_minutes'] and now - last_check > cfg['recheck_minutes'] * 60
            prev_idle = idle
            if new_session or recheck:
                last_check = now
                verdict, photo, best, lock = identify(faces, load_owner(), cfg)
                log(f"check ({'new session' if new_session else 'periodic'}): {verdict} (best score {best:.2f})"
                    + (' -> locking' if lock and cfg['auto_lock'] else ''))
                if lock and cfg['auto_lock']:
                    subprocess.run(['pmset', 'displaysleepnow'])
                unclear_streak = unclear_streak + 1 if verdict in ('unclear', 'noface') else 0
                quiet_alert = verdict == 'unclear' and unclear_streak >= cfg['unclear_alert_after']
                if verdict in ('unclear', 'noface') and not quiet_alert and not (verdict == 'noface' and cfg['alert_on_no_face']):
                    if photo:
                        photo.unlink(missing_ok=True)
                    # look again soon instead of alerting
                    last_check = time.time() - cfg['recheck_minutes'] * 60 + cfg['no_face_recheck_seconds']
                elif verdict != 'owner' and time.time() - last_alert > cfg['alert_cooldown_seconds']:
                    unclear_streak = 0
                    last_alert = time.time()
                    when = time.strftime('%H:%M:%S')
                    if photo:
                        LAST_ALERT.write_text(json.dumps({'photo': str(photo), 'time': when}))
                    if verdict == 'stranger':
                        locked = ' Mac locked.' if lock and cfg['auto_lock'] else ''
                        args = ('Someone else is using your Mac', f'Unrecognised face at {when} (score {best:.2f}).{locked}', photo, 'urgent')
                    elif verdict == 'unclear':
                        args = ("Couldn't confirm it's you", f'Mac in use since a while before {when}; face not clear enough to recognise.', photo, 'low')
                    else:
                        args = ('Your Mac is being used, no face visible', f'Keyboard/trackpad used at {when}, no face in view.', photo, 'high')
                    send_async(cfg, *args, actions=verdict != 'noface')
                    if verdict == 'stranger' and cfg['screenshot_with_alert'] and not lock:
                        shot = screenshot()
                        if shot:
                            send_async(cfg, "What's on your Mac's screen", f'Screenshot at {when}.', shot, 'default', tags='desktop_computer')
                    if verdict == 'stranger':
                        followups_left, next_followup = cfg['followups'], time.time() + cfg['followup_seconds']
                    last_check = time.time()  # so the recheck timer starts after the photos
                # a check takes ~10 s of photos; don't mistake that gap for waking from sleep
                last_loop = time.time()
        except Exception as exc:
            log(f'loop error: {exc}')
        time.sleep(POLL)


def snap():
    """Ask the running watcher (which has camera access) for a photo; wait for its result."""
    SNAP_RESULT.unlink(missing_ok=True)
    SNAP_REQUEST.touch()
    for _ in range(60):
        if SNAP_RESULT.exists():
            res = json.loads(SNAP_RESULT.read_text())
            SNAP_RESULT.unlink(missing_ok=True)
            print(('Photo sent to ntfy. ' if res['ok'] else 'Could not send the photo. ') + res['text'])
            return
        time.sleep(1)
    SNAP_REQUEST.unlink(missing_ok=True)
    sys.exit('No answer from the watcher within 60 s. Is it running? (check Mac status)')


def status(settings):
    cfg = config()
    p = subprocess.run(['launchctl', 'print', f'gui/{os.getuid()}/com.local.intrusion-watch'], capture_output=True, text=True)
    running = p.returncode == 0 and re.search(r'\n\s*state = running', p.stdout)
    idle = idle_seconds() or 0
    batt = subprocess.run(['pmset', '-g', 'batt'], capture_output=True, text=True).stdout
    m = re.search(r'(\d+)%; ([^;]+)', batt)
    ts = tailscale_state()
    last = json.loads(LAST_ALERT.read_text()) if LAST_ALERT.exists() else None
    checks = [l for l in (LOGS / 'intrusion-watch.log').read_text().splitlines() if ' check (' in l or 'follow-up' in l][-1:] \
        if (LOGS / 'intrusion-watch.log').exists() else []
    lines = [
        f"Watcher: {'running' if running else 'NOT running'}",
        f"Screen: {'locked' if screen_locked() else 'unlocked'}, last input {int(idle // 60)} min {int(idle % 60)} s ago",
        f"Battery: {m[1]}% ({m[2].strip()})" if m else 'Battery: unknown',
        f"Tailscale: {ts or 'not installed'}",
        f"Last alert: {last['time'] if last else 'none'}",
        f"Last check: {checks[0][:19] + ' ' + checks[0].split(': ', 1)[-1] if checks else 'none'}",
        f"Face samples: {len(load_owner())}",
    ]
    print('\n'.join(lines))
    if settings:
        print({k: v for k, v in cfg.items() if k != 'topic'})


def enroll(add):
    faces = Faces(config()['detect_threshold'])
    if not add:
        OWNER.unlink(missing_ok=True)
    print('Look at the screen. Slowly turn your head a little left/right/up/down between photos.')
    taken = 0
    while taken < 8:
        photo = take_photo(10_000)
        found = faces.detect(photo) if photo else []
        if photo:
            photo.unlink(missing_ok=True)
        upright = [f for f in found if f['upright'] and f['det'] >= 0.8]
        if not upright:
            print('  skipped: no clear face in view')
            continue
        n = add_owner_samples([max(upright, key=lambda f: f['size'])])
        taken += 1
        print(f'  sample {taken}/8')
    log(f'enrolled; {n} samples')
    print(f'Saved {n} face samples.')


def learn(args):
    """Add the owner's face from photos that wrongly triggered alerts (default: last alert photo)."""
    faces = Faces(config()['detect_threshold'])
    force = '--force' in args
    paths = [Path(a) for a in args if not a.startswith('--')]
    if not paths:
        if not LAST_ALERT.exists():
            sys.exit('Nothing to learn yet: no real alert has happened (test notifications have no photo to learn from).')
        paths = [Path(json.loads(LAST_ALERT.read_text())['photo'])]
    owner, added = load_owner(), []
    for p in paths:
        if not p.exists():
            print(f'{p.name}: photo no longer exists, skipped')
            continue
        found = [f for f in faces.detect(p) if f['q'] >= config()['learn_min_quality']]
        if not found:
            print(f'{p.name}: skipped, face too blurry or cut off to learn safely')
            continue
        best = max(found, key=lambda f: faces.score(f['emb'], owner))
        score = faces.score(best['emb'], owner)
        if score < LEARN_MIN and not force:
            print(f'{p.name}: skipped, face too unlike you (score {score:.2f}); use --force if it really is you')
            continue
        added.append(best)
        print(f'{p.name}: learned (score was {score:.2f})')
    if added:
        n = add_owner_samples(added)
        log(f'learned {len(added)} sample(s); {n} total')
        print(f'Now {n} face samples.')


def forget_last():
    import numpy as np
    info = STATE / 'last_learned.json'
    if not info.exists():
        sys.exit('Nothing to undo')
    meta = json.loads(info.read_text())
    owner = load_owner()[:-meta['count']]
    np.save(OWNER, owner)
    for name in meta['crops']:
        (OWNER_FACES / name).unlink(missing_ok=True)
    info.unlink()
    log(f'forgot last {meta["count"]} sample(s); {len(owner)} total')
    print(f'Removed {meta["count"]} sample(s); {len(owner)} left.')


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if cmd == 'watch':
        watch()
    elif cmd == 'enroll':
        enroll('--add' in sys.argv)
    elif cmd == 'check':
        if not OWNER.exists():
            sys.exit('Not enrolled yet: run enroll first')
        verdict, photo, best, lock = identify(Faces(config()['detect_threshold']), load_owner(), config())
        print(f'{verdict} (best score {best:.2f}, match at {config()["match"]})' + (' [would lock]' if lock else '')
              + (f', photo {photo}' if photo else ''))
    elif cmd == 'learn':
        learn(sys.argv[2:])
    elif cmd == 'forget-last':
        forget_last()
    elif cmd == 'test':
        photo = take_photo(config()['keep_photos'])
        ok = send(config(), 'Test alert from your Mac', 'If you can see this (and a photo), alerts work.', photo, attempts=1)
        print('Sent' + (' with photo' if photo else ' WITHOUT photo (camera blocked?)') if ok else 'Send failed, see log')
    elif cmd == 'status':
        status('--settings' in sys.argv)
    elif cmd == 'snap':
        snap()
    elif cmd == 'topic':
        print(config()['topic'])
    else:
        sys.exit(__doc__)


if __name__ == '__main__':
    main()
