#!/bin/sh
# 容器入口：gunicorn 单 worker + 多线程。
# SQLite 写入靠 BEGIN IMMEDIATE 串行化，多线程下同一数据库文件即可保证一致性；
# 多 worker 会各自持有连接，busy_timeout 也能协调，但单 worker 最稳。
exec gunicorn --bind 0.0.0.0:8000 \
              --workers 1 \
              --threads 8 \
              --timeout 30 \
              wsgi:app
