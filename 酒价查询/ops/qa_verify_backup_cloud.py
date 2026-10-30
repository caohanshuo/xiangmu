"""Verify ten-client acceptance from a new backup restored outside production."""
import datetime
import json
from pathlib import Path
import sqlite3
import subprocess

stage = Path(__file__).resolve().parents[1]
expected = json.loads((stage / 'qa-expected.json').read_text())
def run(args):
    p = subprocess.run(args, text=True, capture_output=True, timeout=180)
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()
run(['sudo', '-n', 'systemctl', 'start', 'wine-backup.service'])
assert 'Result=success' in run(['systemctl', 'show', 'wine-backup.service', '-p', 'Result'])
manifest = max(Path('/home/ubuntu/wine_backups/daily').glob('manifest-*.json'), key=lambda p:p.stat().st_mtime)
destination = Path('/home/ubuntu/wine_backups/recovery-drills') / (
    expected['slug'] + '-' + datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
restored = json.loads(run(['/home/ubuntu/wine/venv/bin/python', '/home/ubuntu/wine/ops/restore_backup.py',
    str(manifest), '--restore-dir', str(destination)]))
registry = sqlite3.connect(restored['clone_registry'])
try:
    owner = registry.execute('SELECT db_path FROM owners WHERE slug=?', (expected['slug'],)).fetchone()
    assert owner, 'QA store missing in restored owner registry'
finally:
    registry.close()
connection = sqlite3.connect(owner[0])
connection.row_factory = sqlite3.Row
try:
    def rows(sql):
        return [dict(row) for row in connection.execute(sql)]
    orders = rows('SELECT order_id,customer,status,pay_status,total,bottles,staff_id FROM orders ORDER BY order_id')
    items = rows('SELECT order_id,wine_index,wine_name,mode,qty,bottles,subtotal FROM order_items ORDER BY order_id')
    wines = rows('SELECT sort_index,name,stock FROM wines ORDER BY sort_index')
    sales = rows('SELECT order_id,wine_index,quantity,total,staff_id,cost_unit,cost_total FROM sales ORDER BY order_id')
    logs = rows("SELECT order_id,wine_index,qty_change,stock_before,stock_after FROM inventory_logs WHERE change_type='order_out' ORDER BY order_id")
    assert len(orders) == len(items) == len(wines) == len(sales) == len(logs) == 10
    assert connection.execute('SELECT COUNT(*) FROM customers').fetchone()[0] == 10
    for index, client in enumerate(expected['clients']):
        product = expected['products'][index]
        order, item, wine, sale, log = (sequence[index] for sequence in (orders,items,wines,sales,logs))
        assert order['order_id'] == client['order_id']
        assert order['status'] == '已配送' and order['pay_status'] == '已结清'
        assert order['customer'] == client['name']
        assert order['total'] == item['subtotal'] == sale['total'] == client['expected_total']
        assert order['bottles'] == item['bottles'] == sale['quantity'] == client['expected_bottles']
        assert order['staff_id'] == sale['staff_id'] == client['worker_id']
        assert item['wine_name'] == wine['name'] == product['name']
        assert item['wine_index'] == sale['wine_index'] == log['wine_index'] == index
        assert item['mode'] == client['mode'] and item['qty'] == client['quantity']
        assert wine['stock'] == product['initial_stock'] - client['expected_bottles']
        assert log['qty_change'] == -client['expected_bottles']
        assert log['stock_before'] == product['initial_stock'] and log['stock_after'] == wine['stock']
        assert sale['cost_unit'] == product['cost'] and sale['cost_total'] == product['cost'] * client['expected_bottles']
    totals = rows('SELECT staff_id,COUNT(*) AS orders,SUM(total) AS total,SUM(bottles) AS bottles FROM orders GROUP BY staff_id ORDER BY staff_id')
    assert len(totals) == 2 and all(worker['orders'] == 5 for worker in totals)
    report = {'result':'TEN_CLIENT_DATABASE_AND_BACKUP_OK','slug':expected['slug'],
        'orders':len(orders),'customers':10,'total':sum(row['total'] for row in orders),
        'bottles':sum(row['bottles'] for row in orders),'settled':10,
        'cost':sum(row['cost_total'] for row in sales), 'workers':totals,
        'backup_manifest':str(manifest),'backup_databases':restored['databases'],
        'registered_stores':restored['registered_stores'],'recovery_clone':str(destination),
        'order_rows':orders,'stock_rows':wines,'inventory_logs':logs}
    print(json.dumps(report,ensure_ascii=False))
finally:
    connection.close()
