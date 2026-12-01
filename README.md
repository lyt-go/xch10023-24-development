# 流转 · 投递中心

接收投递请求，分配可过期的执行租约并核对完成回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 确认箱

投递提醒只登记异常类别和时限不够，确认箱把超时投递变成可办事项，串起异常提醒、异常认领回执与重投计划：

```sh
# 轮询：连续两次轮询仍逾期才派出异常提醒，可重复调用且幂等
curl -X POST http://127.0.0.1:8000/api/dispatch/reminders/poll
# 确认箱清单（默认只看在箱提醒，?include_handled=true 可看消失原因）
curl http://127.0.0.1:8000/api/dispatch/reminders
# 值班员签收异常认领回执，拿到回执编号与继续办理时刻
curl -X POST http://127.0.0.1:8000/api/dispatch/reminders/1/claim -H 'Content-Type: application/json' -d '{"worker":"值班-甲"}'
# 到达继续办理时刻后，重投计划只认真实有效的认领，按原编号受理，不生成新投递
curl -X POST http://127.0.0.1:8000/api/dispatch/reminders/1/retry -H 'Content-Type: application/json' -d '{"worker":"值班-甲"}'
# 确认失败后由原签收岗位接续原动作
curl -X POST http://127.0.0.1:8000/api/dispatch/retries/1/continue -H 'Content-Type: application/json' -d '{"worker":"值班-甲"}'
# 按投递编号核对完整链路：承办岗位、资格时刻、重投与办结结果
curl http://127.0.0.1:8000/api/dispatch/jobs/1/trace
```

约束：

- 同一租约世代的异常只派给一个有效岗位；重复轮询或重启后不会改派给另一个人，重复签收对原岗位幂等。
- 办结消息迟到时，`POST /api/dispatch/jobs/{id}/completion-visibility` 可先隐藏、恢复后再调和：无人签收的提醒记为「回执已办」并离开确认箱；已签收的只补记回执时刻，承办岗位与签收时刻不被覆盖。
- 办结恢复可见后再请求重投返回 409，绝不产生新的同编号投递；重投请求本身幂等，重复调用返回同一份计划。
- 重新领取会进入新的租约世代，新异常独立派单，旧提醒不复活。
- 时限可用环境变量调整：`DISPATCH_LEASE_SECONDS`（租约秒数，默认 60）、`DISPATCH_RETRY_DELAY_SECONDS`（签收后多久有资格继续，默认 30）。
