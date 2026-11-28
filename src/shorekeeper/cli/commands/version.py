import shorekeeper


# 打印当前 shorekeeper 包的版本号
def cmd_version() -> None:
    print(shorekeeper.__version__)
