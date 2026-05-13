import sqlite3
import os
from datetime import datetime, date
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'warehouse.db')


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = get_db()
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT DEFAULT '',
            location TEXT DEFAULT '',
            total_quantity INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL,
            borrower TEXT NOT NULL,
            contact TEXT DEFAULT '',
            quantity INTEGER NOT NULL,
            borrow_date TEXT NOT NULL,
            expected_return_date TEXT NOT NULL,
            actual_return_date TEXT DEFAULT NULL,
            reason TEXT DEFAULT '',
            return_notes TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT '借出中',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (item_id) REFERENCES items(id)
        );
    ''')
    conn.commit()
    # 兼容旧数据库：添加可能缺失的列
    try:
        conn.execute("ALTER TABLE records ADD COLUMN return_notes TEXT DEFAULT ''")
        conn.commit()
    except sqlite3.OperationalError:
        pass  # 列已存在
    conn.close()


# ==================== 辅助函数 ====================

def get_available_quantity(item_id, conn):
    """计算物品当前可用数量"""
    item = conn.execute("SELECT total_quantity FROM items WHERE id = ?", (item_id,)).fetchone()
    if not item:
        return 0
    borrowed = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) FROM records WHERE item_id = ? AND status IN ('借出中', '逾期')",
        (item_id,)
    ).fetchone()[0]
    return item['total_quantity'] - borrowed


def update_overdue_status():
    """将超过预计归还时间且未归还的记录标记为逾期"""
    conn = get_db()
    today = date.today().isoformat()
    conn.execute(
        "UPDATE records SET status = '逾期' WHERE status = '借出中' AND expected_return_date < ?",
        (today,)
    )
    conn.commit()
    conn.close()


# ==================== 页面路由 ====================

@app.route('/')
def index():
    return render_template('index.html')


# ==================== 物品 API ====================

@app.route('/api/items', methods=['GET'])
def list_items():
    conn = get_db()
    rows = conn.execute("SELECT * FROM items ORDER BY created_at DESC").fetchall()
    items = []
    for r in rows:
        available = get_available_quantity(r['id'], conn)
        items.append({
            'id': r['id'],
            'name': r['name'],
            'category': r['category'],
            'location': r['location'],
            'total_quantity': r['total_quantity'],
            'available_quantity': available,
            'created_at': r['created_at'],
        })
    conn.close()
    return jsonify(items)


@app.route('/api/items', methods=['POST'])
def add_item():
    data = request.get_json()
    if not data or not data.get('name'):
        return jsonify({'error': '物品名称不能为空'}), 400
    conn = get_db()
    conn.execute(
        "INSERT INTO items (name, category, location, total_quantity) VALUES (?, ?, ?, ?)",
        (data['name'], data.get('category', ''), data.get('location', ''), int(data.get('total_quantity', 1)))
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '添加成功'})


@app.route('/api/items/<int:item_id>', methods=['PUT'])
def update_item(item_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': '数据不能为空'}), 400
    conn = get_db()
    conn.execute(
        "UPDATE items SET name=?, category=?, location=?, total_quantity=? WHERE id=?",
        (data['name'], data.get('category', ''), data.get('location', ''),
         int(data.get('total_quantity', 1)), item_id)
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '更新成功'})


@app.route('/api/items/<int:item_id>', methods=['DELETE'])
def delete_item(item_id):
    conn = get_db()
    active = conn.execute(
        "SELECT COUNT(*) FROM records WHERE item_id = ? AND status IN ('借出中', '逾期')",
        (item_id,)
    ).fetchone()[0]
    if active > 0:
        conn.close()
        return jsonify({'error': '该物品仍有未归还的借出记录，无法删除'}), 400
    conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    conn.execute("DELETE FROM records WHERE item_id = ?", (item_id,))
    conn.commit()
    conn.close()
    return jsonify({'message': '删除成功'})


# ==================== 借出记录 API ====================

@app.route('/api/records', methods=['GET'])
def list_records():
    update_overdue_status()
    conn = get_db()
    item_id = request.args.get('item_id')
    status_filter = request.args.get('status')
    keyword = request.args.get('keyword', '').strip()

    sql = '''
        SELECT r.*, i.name as item_name, i.category as item_category
        FROM records r JOIN items i ON r.item_id = i.id
        WHERE 1=1
    '''
    params = []
    if item_id:
        sql += ' AND r.item_id = ?'
        params.append(item_id)
    if status_filter:
        sql += ' AND r.status = ?'
        params.append(status_filter)
    if keyword:
        sql += ' AND (i.name LIKE ? OR r.borrower LIKE ? OR r.reason LIKE ?)'
        like = f'%{keyword}%'
        params.extend([like, like, like])

    sql += ' ORDER BY r.created_at DESC'
    rows = conn.execute(sql, params).fetchall()
    records = [{
        'id': r['id'],
        'item_id': r['item_id'],
        'item_name': r['item_name'],
        'item_category': r['item_category'],
        'borrower': r['borrower'],
        'contact': r['contact'],
        'quantity': r['quantity'],
        'borrow_date': r['borrow_date'],
        'expected_return_date': r['expected_return_date'],
        'actual_return_date': r['actual_return_date'],
        'reason': r['reason'],
        'status': r['status'],
        'return_notes': r['return_notes'],
        'created_at': r['created_at'],
    } for r in rows]
    conn.close()
    return jsonify(records)


@app.route('/api/records', methods=['POST'])
def add_record():
    data = request.get_json()
    required = ['item_id', 'borrower', 'quantity', 'borrow_date', 'expected_return_date']
    for field in required:
        if not data.get(field):
            return jsonify({'error': f'字段 {field} 不能为空'}), 400

    conn = get_db()
    available = get_available_quantity(data['item_id'], conn)
    if int(data['quantity']) > available:
        conn.close()
        return jsonify({'error': f'可用数量不足（当前可用: {available}）'}), 400

    conn.execute(
        '''INSERT INTO records (item_id, borrower, contact, quantity,
           borrow_date, expected_return_date, reason, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, '借出中')''',
        (data['item_id'], data['borrower'], data.get('contact', ''),
         int(data['quantity']), data['borrow_date'],
         data['expected_return_date'], data.get('reason', ''))
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '借出成功'})


@app.route('/api/records/<int:record_id>/return', methods=['PUT'])
def return_record(record_id):
    data = request.get_json() or {}
    return_date = data.get('actual_return_date', date.today().isoformat())
    return_notes = data.get('return_notes', '')
    conn = get_db()
    conn.execute(
        "UPDATE records SET actual_return_date = ?, return_notes = ?, status = '已归还' WHERE id = ?",
        (return_date, return_notes, record_id)
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '归还成功'})


@app.route('/api/records/<int:record_id>', methods=['PUT'])
def update_record(record_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': '数据不能为空'}), 400
    conn = get_db()
    conn.execute(
        '''UPDATE records SET borrower=?, contact=?, quantity=?,
           borrow_date=?, expected_return_date=?, reason=?
           WHERE id=?''',
        (data['borrower'], data.get('contact', ''), int(data['quantity']),
         data['borrow_date'], data['expected_return_date'],
         data.get('reason', ''), record_id)
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '更新成功'})


@app.route('/api/records/<int:record_id>', methods=['DELETE'])
def delete_record(record_id):
    conn = get_db()
    conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()
    return jsonify({'message': '删除成功'})


# ==================== 统计数据 API ====================

@app.route('/api/stats', methods=['GET'])
def get_stats():
    update_overdue_status()
    conn = get_db()
    total_items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    total_borrowed = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) FROM records WHERE status IN ('借出中', '逾期')"
    ).fetchone()[0]
    total_overdue = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status = '逾期'"
    ).fetchone()[0]
    total_returned = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status = '已归还'"
    ).fetchone()[0]
    conn.close()
    return jsonify({
        'total_items': total_items,
        'total_borrowed': total_borrowed,
        'total_overdue': total_overdue,
        'total_returned': total_returned,
    })


if __name__ == '__main__':
    init_db()
    app.run(debug=True, host='0.0.0.0', port=5000)
