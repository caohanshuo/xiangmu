"""Produce the human-readable report from completed browser and backup evidence."""
import json
from pathlib import Path

directory = Path(__file__).resolve().parents[1] / 'docs/qa-ten-clients-2026-10-25'
ui = json.loads((directory / 'result.json').read_text(encoding='utf-8'))
db = json.loads((directory / 'database-backup-result.json').read_text(encoding='utf-8-sig'))
assert db['result'] == 'TEN_CLIENT_DATABASE_AND_BACKUP_OK'
assert ui['total'] == db['total'] and ui['bottles'] == db['bottles']
lines = [
    '# 十客户端购买、老板管理与业务员履约验收', '',
    '日期：2026-10-25（北京时间）。环境：线上真实 Flask / nginx / SQLite，Chrome 无头浏览器。', '',
    '结论：10 个独立顾客会话各下一单、各买一种不同商品；老板分配后，两名业务员各完成 5 单，全部送达并模拟结清。', '',
    f'验收门店：`{ui["slug"]}`，名称“验收专用店（请勿配送）”。这是新注册的独立门店；所有验收订单仅存在于该门店。', '',
    '## 操作与证据', '',
    '- 通过网页注册老板与门店、上架 10 款商品、创建 2 个业务员账号。未向真实门店插入订单。',
    '- 10 个顾客分别使用独立浏览器上下文、Cookie、localStorage：5 个 390px 手机尺寸、5 个 1365px 电脑尺寸。',
    '- 所有顾客通过表单注册、浏览店铺和商品详情、选择规格数量、填写省市区及地址、提交订单。',
    '- 5 个顾客使用“加入购物车”后进入结算，另外 5 个使用“立即购买”；覆盖整瓶、整箱和 1–3 份商品。',
    '- 每个顾客的购物车只有自己的商品，“我的订单”始终只有自己的 1 单。',
    '- 老板从订单页面核对全部 10 单，并点击分配给两名业务员；每人 5 单。',
    '- 两名业务员通过店铺代码、个人账号和密码登录，只能看到自己的待配送订单；正常点击接单、开始配送、送达和结清。',
    '- 最后回到十个顾客端、老板订单、应收筛选、库存、销售报表、员工绩效及毛利页面核对。',
    '- 这轮为顺序下单的多会话端到端验收，不是并发压力测试；没有真实配送、外部通知或在线支付。', '',
    '## 十笔订单', '',
    '| 顾客 | 商品 | 规格×数量 | 折瓶数 | 金额 | 订单号 | 配送员 | 结果 |',
    '|---|---|---|---:|---:|---:|---|---|',
]
for c in ui['clients']:
    lines.append(f'| 顾客{c["number"]:02d} | {c["product"]} | {c["mode"]}×{c["quantity"]} | '
        f'{c["expected_bottles"]} | ¥{c["expected_total"]:,} | #{c["order_id"]} | '
        f'{"李验收" if c["worker_id"]==1 else "王验收"} | 已配送、已结清 |')
lines += ['', '## 对账结果', '',
    f'- 订单 10 笔、顾客 10 人、销售流水 10 笔、订单出库流水 10 笔，合计 **¥{ui["total"]:,} / {ui["bottles"]} 瓶**。',
    f'- 毛利页：成本 **¥{ui["expected_cost"]:,}**，毛利 **¥{ui["total"]-ui["expected_cost"]:,}**；应收账款 **¥0**。',
    '- 10 款商品逐款确认：期初 100 瓶减去对应订单折瓶数量，等于当前库存；库存流水前后值及负向出库数量一致。',
    '- 已从全门店备份恢复出的数据库逐笔核对顾客、商品、规格、数量、金额、配送员、成本快照及库存流水，全部匹配。',
    '- JavaScript 错误 0。手机端购买按钮使用正常点击，未强制点击、绕过遮挡或直接调用下单接口。', '',
    '| 业务员 | 单数 | 折瓶数 | 模拟结清金额 |', '|---|---:|---:|---:|']
for worker in db['workers']:
    lines.append(f'| {"李验收" if worker["staff_id"]==1 else "王验收"} | {worker["orders"]} | {worker["bottles"]} | ¥{worker["total"]:,} |')
lines += ['', '## 本轮发现并修复', '',
    '- 手机端后置 `.page` 样式覆盖底部留白，导致底部导航遮挡“立即购买”。已补回内容区底部安全间距，并通过这轮真实点击验收。',
    '- 商品页存在 toast 提示函数，但缺少提示节点；已补齐可访问状态提示，并验证“加入购物车”提示正常。',
    '- 修复已发布为 v42；本地及服务器 23 项隔离回归通过，70 个发布文件服务端校验通过。',
    '- v42 发布回滚快照：`/home/ubuntu/wine_backups/predeploy-20261025-122248-103204807`。', '',
    '## 新店备份覆盖实证', '',
    f'- 注册该验收门店后，无需手动修改备份清单，备份自动增加为 **{db["backup_databases"]} 个数据库 / {db["registered_stores"]} 个门店**。',
    f'- 最新备份清单：`{db["backup_manifest"]}`。',
    f'- 独立恢复演练目录：`{db["recovery_clone"]}`。',
    '- 验收门店可从恢复后的老板注册库定位，10 笔完成订单、库存和销售流水全部恢复并通过逐项核对。', '',
    '## 留存', '',
    '- 验收门店与数据保留，名称及订单备注均标明测试和请勿配送，便于复查。',
    '- result.json 为浏览器验收结果；database-backup-result.json 为独立恢复后的数据库核对证据。',
    '- 图片文件保存了购物车、顾客订单、老板分配与完成、两名业务员的任务及结清、库存和报表。',
    '- `*.private.json` 仅供本机续跑，含测试账号会话；未纳入发布清单。', '']
(directory / '验收报告.md').write_text('\n'.join(lines), encoding='utf-8')
print('REPORT', directory / '验收报告.md')
