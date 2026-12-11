"""联调用图像处理函数；不是正式视觉识别算法。"""

import json
import os


def mean_luma(header, pixels):
    y_plane = pixels[:header["width"] * header["height"]]
    return {"mean_luma": sum(y_plane) / len(y_plane)}


def mean_luma_with_model_observation(header, pixels):
    observation = header['metadata']['ssh_model_observation']
    if observation['synchronization_qualified'] is not False:
        raise ValueError('模型观察不能声明为已认证同步')
    return {**mean_luma(header, pixels), 'observed_model_step': observation['state']['model_step']}


def record_result(record):
    with open(os.environ["HIL_VIDEO_RESULT_SINK_PATH"], "a", encoding="utf-8") as output:
        output.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"status": "RECORDED_FOR_TEST"}


def fail_result(_record):
    raise RuntimeError("测试结果适配器失败")
