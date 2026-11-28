# kubelet-device-plugin-recovery-validator

验证设备插件、Allocate 和节点恢复状态。

## 背景

设备插件（device plugin）重启后会重新向 kubelet 注册并上报设备，但旧
Pod 的 Allocate 结果未必能恢复：kubelet 的 device manager checkpoint 仍
认为设备已分配，而插件侧状态已丢失，新 Pod 可能被分配到同一设备，产生
重复分配；旧 Pod 删除后其 Allocate 记录可能晚到，产生孤儿分配。

本项目实现一个**离线状态对账器**：输入 Pod、设备、Allocate 响应、设备
健康状态和插件重启事件，计算每个设备的真实归属，并输出重复分配、孤儿
分配和恢复动作。

## 重要说明

**本对账器不连接 kubelet。** 它是一个纯内存的确定性状态机，不访问
apiserver、kubelet 的 device plugin socket 或 checkpoint 文件。所有输入
都通过 API 显式注入，便于测试和离线回放事件日志。

## 对账规则

- **真实归属**：同一设备的多条 Allocate 记录中，存活 Pod 里时间戳最早
  的响应胜出（与 kubelet checkpoint 的先到先得语义一致）。
- **重复分配**：同一设备被多个存活 Pod 持有时，最早的持有者为真实属
  主，其余 Pod 收到 `reallocate_pod` 动作。
- **孤儿分配**：Allocate 记录对应的 Pod 已删除/终止（或未知）时，输出
  `release_device` 动作释放设备。
- **设备不可分配**：设备在插件重启后未被重新上报（部分恢复/设备消失）
  或健康状态变为 Unhealthy 时，输出 `mark_device_unhealthy` 并驱逐
  （`evict_pod`）其属主 Pod。
- **晚到的旧 Allocate**：按时间戳排序参与对账，不会抢占已归属设备；
  若对应 Pod 已删除，则按孤儿处理。

## 使用示例

```python
from device_reconciler import Reconciler, Pod, Device, AllocateResponse

rec = Reconciler()
rec.load(
    pods=[Pod(uid="p1", name="trainer")],
    devices=[Device(device_id="gpu0", plugin_name="gpu")],
    allocate_responses=[
        AllocateResponse(pod_uid="p1", device_ids=("gpu0",), timestamp=1.0),
    ],
)

# 插件重启，只重新上报了部分设备（部分恢复）
rec.plugin_restarted("gpu", [])

report = rec.reconcile()
print(report.ownership)  # {'gpu0': 'p1'}
for action in report.actions:
    print(action.action_type.value, action.device_id, action.reason)
```

## 运行测试

需要 Python 3.8.2+：

```bash
python -m unittest
```

测试覆盖：插件重启（完全/部分恢复）、旧 Allocate 晚到、设备消失与健
康变化、重复分配、Pod 删除与重建。

## 目录结构

- `device_reconciler/models.py` — Pod、Device、AllocateResponse、报告与动作类型
- `device_reconciler/reconciler.py` — 事件摄入与对账逻辑
- `tests/test_reconciler.py` — 单元测试
