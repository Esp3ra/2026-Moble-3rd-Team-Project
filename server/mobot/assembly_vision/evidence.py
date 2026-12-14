"""Private camera evidence endpoint. Reads existing frames; never opens a camera.

Fixed ROI templates must be taught with the final camera/lighting/part layout.
Blank, stale, ambiguous, occluded or displaced views fail closed.
"""
import json
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path

import cv2
import numpy as np
from flask import Flask, request
from factory_v1.common import Fault, SPEC, require, identifier, spec
from factory_v1.assembly_parts import IDS, enabled_parts, require_enabled_order


def image_file(path):
    image = cv2.imdecode(np.frombuffer(Path(path).read_bytes(), np.uint8), cv2.IMREAD_COLOR)
    require(image is not None, '영상 파일을 읽을 수 없습니다.', 503, 'DEVICE_UNAVAILABLE')
    return image


class PublishedFrames:
    """Read-only bridge for the existing side-camera observer's atomic publication."""
    def __init__(self, manifest, identity):
        self.path, self.identity = Path(manifest), identity

    def sample(self):
        before = json.loads(self.path.read_text(encoding='utf-8-sig'))
        require(before.get('stage') == 'streaming_unvalidated' and before.get('camera', {}).get('path') == self.identity,
                '등록된 관측 카메라가 아닙니다.', 503, 'DEVICE_UNAVAILABLE')
        stamp = before['time']
        require(0 <= time.time()-stamp < .8, '카메라 프레임이 오래됐습니다.', 503, 'DEVICE_UNAVAILABLE')
        image = image_file(before['frame_file'])
        after = json.loads(self.path.read_text(encoding='utf-8-sig'))
        require(before.get('pid') == after.get('pid') and before.get('frames') == after.get('frames'), '프레임 갱신 중입니다.', 503, 'DEVICE_UNAVAILABLE')
        captured = datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        return image, str(before['pid'])+':'+str(before['frames']), captured


class TemplateEvidence:
    def __init__(self, profile, base_directory):
        self.p, self.base = profile, Path(base_directory)
        require(profile.get('approved') is True, '관측 템플릿 실물 검증이 필요합니다.', 422, 'STALE_CALIBRATION')
        from factory_v1.pose_math import age_ms
        self.active = enabled_parts(profile)
        require(age_ms(profile['valid_until']) < 0, '관측 프로필이 만료됐습니다.', 422, 'STALE_CALIBRATION')
        require(.8 <= profile['minimum_score'] <= 1 and .02 <= profile['minimum_margin'] <= .5, '관측 임계값 오류')
        require(bool(profile.get('anchors')), '카메라 위치 확인용 고정 배경이 필요합니다.')
        for phase in ('HELD', 'PLACED'):
            require(isinstance(profile.get(phase), dict)
                    and set(self.active) <= set(profile[phase]) <= set(IDS),
                    '준비된 주문 ID의 파지·장착 템플릿을 모두 등록하세요.', 422, 'STALE_CALIBRATION')
        self.templates = {}
        for row in [*profile['anchors'], profile['EMPTY'], *profile['HELD'].values(), *profile['PLACED'].values()]:
            file = row['template']
            template = image_file(self.base/file)
            require(float(np.std(template)) >= 8, '무늬 없는 템플릿은 확인 근거가 될 수 없습니다.')
            x, y, width, height = row['roi']
            require(all(type(v) is int and v >= 0 for v in (x, y)) and width > 0 and height > 0 and template.shape[:2] == (height, width), '템플릿과 ROI 크기 오류')
            self.templates[file] = template
        for phase in ('HELD', 'PLACED'):
            for choices in SPEC.values():
                require(len({tuple(profile[phase][code]['roi']) for code in choices if code in profile[phase]}) == 1, '동일 슬롯 종류는 같은 관측 영역으로 비교해야 합니다.')

    def score(self, image, row):
        x, y, w, h = row['roi']
        patch = image[y:y+h, x:x+w]
        template = self.templates[row['template']]
        if patch.shape != template.shape or float(np.std(patch)) < 8: return -1.
        score = float(cv2.matchTemplate(patch, template, cv2.TM_CCOEFF_NORMED)[0, 0])
        return score if np.isfinite(score) else -1.

    def verify(self, frame, phase, code=None):
        from factory_v1.pose_math import age_ms
        require(age_ms(self.p['valid_until']) < 0, '관측 프로필이 만료됐습니다.', 422, 'STALE_CALIBRATION')
        require(list(frame.shape[1::-1]) == self.p['image_size'], '카메라 해상도가 달라졌습니다.', 422, 'STALE_CALIBRATION')
        require(all(self.score(frame, row) >= self.p['minimum_score'] for row in self.p['anchors']), '고정 배경이 바뀌었거나 카메라가 가려졌습니다.', 422, 'STALE_CALIBRATION')
        if phase == 'GUARD': return True
        if phase == 'EMPTY':
            require(self.score(frame, self.p['EMPTY']) >= self.p['minimum_score'], '대기 위치 집게가 비었는지 확인할 수 없습니다.', 422, 'RECONCILE_REQUIRED')
            return True
        require(phase in ('HELD', 'PLACED'), '관측 단계 오류')
        group = next((values for values in SPEC.values() if code in values), None)
        require(group is not None and code in self.active, '준비되지 않은 부품 관측 요청입니다.', 422, 'STALE_CALIBRATION')
        scores = {candidate: self.score(frame, self.p[phase][candidate]) for candidate in group if candidate in self.p[phase]}
        competitors = [value for candidate, value in scores.items() if candidate != code]
        # Optional inactive templates still reject visually ambiguous parts.
        require(scores[code] >= self.p['minimum_score']
                and (not competitors or scores[code]-max(competitors) >= self.p['minimum_margin']),
                '주문 부품의 파지·장착을 구별할 수 없습니다.', 422, 'RECONCILE_REQUIRED')
        return True


def create_app(source, verifier, token):
    require(isinstance(token, str) and len(token) >= 32, '독립 관측 인증키가 필요합니다.')
    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 8192

    @app.post('/observe')
    def observe():
        require(secrets.compare_digest(request.headers.get('Authorization', ''), 'Bearer '+token), '인증 실패', 401, 'UNAUTHORIZED')
        data = request.get_json(silent=True)
        require(isinstance(data, dict), '관측 요청 오류')
        identifier(data.get('request_id'))
        require(data.get('calibration_id') == verifier.p['calibration_id'], '관측 보정 ID 불일치', 422, 'STALE_CALIBRATION')
        phase = data.get('phase')
        require(phase in ('GUARD', 'EMPTY', 'HELD', 'PLACED'), '관측 단계 오류')
        if data.get('spec') is not None:
            require_enabled_order(verifier.p, data['spec'])
        if phase in ('HELD', 'PLACED'):
            identifier(data.get('command_id')); identifier(data.get('cycle_id'))
            spec(data.get('spec'))
            require(data.get('part_id') in data['spec'].values(), '주문에 없는 부품입니다.')
        # New frames after this request; multiple distinct observations for physical evidence.
        requested = time.time()
        wanted, seen, last = (1 if phase == 'GUARD' else 3), set(), None
        deadline = time.monotonic()+.75
        while len(seen) < wanted and time.monotonic() < deadline:
            try:
                frame, frame_id, captured = source.sample()
            except (OSError, ValueError, Fault):
                time.sleep(.025)
                continue
            captured_time = datetime.fromisoformat(captured.replace('Z', '+00:00')).timestamp()
            if requested <= captured_time <= time.time() and frame_id not in seen:
                verifier.verify(frame, phase, data.get('part_id'))
                seen.add(frame_id)
                last = (frame_id, captured)
            if len(seen) < wanted: time.sleep(.025)
        require(len(seen) >= wanted, '새 프레임 관측 시간이 지났습니다.', 503, 'DEVICE_UNAVAILABLE')
        return dict(request_id=data['request_id'], calibration_id=verifier.p['calibration_id'], frame_id=last[0], captured_at=last[1], verified=True)

    @app.errorhandler(Fault)
    def fault(error): return error.body, error.status

    @app.after_request
    def headers(response):
        response.headers['Cache-Control'] = 'no-store'
        return response
    return app


def main():
    import argparse
    from werkzeug.serving import make_server
    parser = argparse.ArgumentParser(description='Read-only camera evidence for ARM; loopback only')
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding='utf-8-sig'))
    verifier = TemplateEvidence(config['profile'], args.config.parent)
    source = PublishedFrames(config['manifest'], config['camera_identity'])
    server = make_server('127.0.0.1', config.get('port', 8110), create_app(source, verifier, config['token']), threaded=True)
    try: server.serve_forever()
    finally: server.server_close()


if __name__ == '__main__': main()
