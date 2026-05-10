FROM python:3.12

# 审计日志服务只使用 Python 标准库,源码、测试和项目元数据都在 /app 中运行。
WORKDIR /app

# 复制 audit_trail 模型 / HTTP 路由 / 测试 / 文档,作为评审看到的初始代码现场。
COPY . /app/

# 构建镜像时先跑 store / router 测试,再把通过验证的代码固化为干净 Git 仓库。
RUN python -m unittest discover -s tests \
    && git init -b main \
    && git config user.email "agent@example.invalid" \
    && git config user.name "Agent Fixture" \
    && git add . \
    && git commit -m "Initial audit trail fixture"

EXPOSE 8805

# 默认启动审计事件 HTTP 服务,质检可通过 /health、/events、/metrics 等验证运行状态。
CMD ["python", "-m", "audit_trail.server"]
