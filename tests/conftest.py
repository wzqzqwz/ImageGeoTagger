"""pytest 全局配置：将项目根目录加入 sys.path，使测试可直接 import 项目模块"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
