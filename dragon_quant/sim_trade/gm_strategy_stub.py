"""gm 策略占位文件（sidecar 用）：不需要行情事件，只为 gm.run() 提供策略上下文。"""


def init(context):
    pass


def on_bar(context, bars):
    pass


def on_tick(context, tick):
    pass


def on_order_status(context, order):
    pass


def on_execution_report(context, execrpt):
    pass


def on_account_status(context, account_status):
    pass


def on_shutdown(context):
    pass
