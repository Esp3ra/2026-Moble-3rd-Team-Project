"""2026-11-13 GUI observations: J2 1.5 degrees, J4 2 degrees.

Working command increments in this posture, NOT an absolute minimum or exact
travel. Reversal/friction/load affect measured response. Historical v1/native
profiles must not be used by this controller. Columns: negative, positive.
"""
HOST = '192.0.2.25'
STEPS = ((2.5,2.5),(1.5,1.5),(1.5,1.5),(2.,2.),(2.5,2.5),(2.,1.5))


def observed_step(axis, sign, simulate, host):
    if type(axis) is not int or not 0<=axis<6 or sign not in (-1,1):
        raise ValueError('관절 또는 방향 오류')
    if simulate: return 1.
    if host != HOST:
        raise ValueError('이 IP에는 실측 설정이 없습니다. 조정 각도를 직접 선택하세요.')
    return STEPS[axis][1 if sign>0 else 0]
