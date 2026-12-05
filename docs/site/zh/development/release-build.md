# 构建发布

## Wheel 构建

从仓库根目录执行：

```bash
uv build
```

或使用标准 Python build frontend：

```bash
python -m pip install build
python -m build
```

构建过程会：

1. 在 `dojoagents/dashboard/web` 下运行 `npm install && npm run build`。
2. 成功后移除 `node_modules`。
3. 将 `web/dist/` 打包进 wheel。

## 安装 Wheel

```bash
uv pip install dist/dojoagents-0.2.13-py3-none-any.whl
```

预构建 wheel 用户不需要 Node.js。

## OpenAI SDK 依赖与制品校验

当前支持范围为 `openai>=2.8,<3`，uv.lock 固定并验证 `2.54.0`。pyproject.toml、requirements.txt 与 uv.lock 必须同步；`tests/test_openai_dependency_contract.py` 防止约束或锁意外回退到 1.x/跳到未验证的 3.x。

构建服务镜像会安装 wheel 中 METADATA 声明的依赖。修改源码或使用 Docker `--no-cache` 不会重建 dist 里的旧 wheel；同为 0.2.13 的包也可能包含不同依赖声明。发布前读取 wheel 的 `Requires-Dist`，确认其中为 `openai<3,>=2.8`，并核对构建制品的 SHA-256。

模型 Provider、SSE、工具调用、异常/重试与取消回归应在锁定的 SDK 下运行。升级 Python SDK 不改变已有模型名、base_url 或身份凭据。冻结的任务会核验运行包版本/指纹，部署前按既有升级流程核对，禁止自动改写历史 Release。
