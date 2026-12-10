#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""程序入口：启动图形界面。

    python run.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from niu_app.app import main

if __name__ == "__main__":
    main()
