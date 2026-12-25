# MovieClaw Trakt 插件

## 改同步行为之前

1. **先读 [docs/sync-rules.zh-CN.md](docs/sync-rules.zh-CN.md)。** 它写明每种同步由什么触发、写到哪里、怎样去重，以及对应的测试。
2. 对照文档逐条想：第一次看完、中途停下、续播、重看、剧集、延迟重投、没收到开始或停止事件、「正在观看」开和关、从 Trakt 导入。这次改动会影响哪几条？
3. 行为变了，**同一次提交里**一起改代码、文档和测试。新规则要有一个改动前会失败的测试。
4. 旧测试失败时，先确认是不是弄坏了旧行为。不要为了让测试通过而改掉它的期望。
5. **行为变化要单独、明确地告诉用户**，写清楚以前怎样、以后怎样、谁会受影响，并等他答复。只写进 CHANGELOG 或发版说明不算。

## 容易弄错的事实

- MovieClaw 只在「未看变成已看」时发完成信号，重看没有。
- 播放流水里的 `completed` 是 MovieClaw 事后算的，不等于当时发过完成事件。
- Trakt 会把超过 80% 的停止记成已看。
- 自动导入会先把片子标成已看，之后在 MovieClaw 第一次看也按重看处理。

## 验证

```bash
python -m ruff check trakt_sync tests scripts
python -m pytest -q
python -m pytest -q marketplace/tests
node --test tests/*web.test.cjs
# 真实 MovieClaw 服务端。CI 用 v0.44.0，发版前再用 NAS 上的版本跑一遍
MOVIECLAW_HOST_QA=1 PYTHONPATH=<MovieClaw 源码>/src python -m pytest -q
```

测试不得连接真实 Trakt 账号或用户的服务器。
