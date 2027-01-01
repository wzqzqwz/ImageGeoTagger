# 从主模块导入入口函数
from main import main

# 仅在作为脚本/程序入口直接执行时启动（防止被 import 或 multiprocessing
# spawn 重新导入 __main__ 时重复拉起 GUI 主循环）；PyInstaller 入口脚本同样
# 以 __name__ == '__main__' 执行，不受影响
if __name__ == '__main__':
    main()
