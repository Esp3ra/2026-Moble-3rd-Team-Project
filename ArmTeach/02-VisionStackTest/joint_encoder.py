"""myCobot 280 measured encoder convention; never remap joint IDs."""
POLARITY = (-1, -1, 1, -1, -1, -1)
DEGREES_PER_COUNT = 360 / 4096


def encoder_angle(axis, encoder):
    if type(encoder) is not int or not 0 <= encoder <= 4095:
        raise ValueError('엔코더 응답 범위 오류')
    return POLARITY[axis] * (encoder - 2048) * DEGREES_PER_COUNT


def encoder_target(axis, encoder, angle, signed_step):
    if abs(encoder_angle(axis, encoder) - angle) > .2:
        raise RuntimeError('현재 각도와 엔코더가 일치하지 않아 목표를 보내지 않았습니다.')
    target = encoder + POLARITY[axis] * round(signed_step / DEGREES_PER_COUNT)
    return target, encoder_angle(axis, target)
