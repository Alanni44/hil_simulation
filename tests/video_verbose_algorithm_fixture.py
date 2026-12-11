"""验证算法输出不会混入接收控制消息；不是正式视觉算法。"""

print("测试算法模块加载")


def process(_header, _pixels):
    print("测试算法处理 " + "x" * 100000)
    return {"status": "test"}


def result_sink(_record):
    print("测试结果适配输出")
    return {"status": "test"}
