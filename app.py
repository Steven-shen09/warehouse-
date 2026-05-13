import sqlite3
import os
import re
from datetime import datetime, date
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from flask import Flask, jsonify, render_template, request, session, redirect, url_for

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY', 'warehouse-secret-key-change-in-production-2026')
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'warehouse.db')


@app.after_request
def set_charset(response):
    ct = response.content_type or 'text/html'
    if 'charset' not in ct:
        response.headers['Content-Type'] = ct + '; charset=utf-8'
    return response

APPROVAL_THRESHOLD = 5000  # 金额阈值, 超过此值需要上级审核

# ==================== 数据库 ====================

def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    conn = get_db()
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '',
            role TEXT NOT NULL DEFAULT 'user' CHECK(role IN ('admin', 'approver', 'senior_approver', 'user')),
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT DEFAULT '',
            location TEXT DEFAULT '',
            total_quantity INTEGER NOT NULL DEFAULT 1,
            value REAL NOT NULL DEFAULT 0,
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
            status TEXT NOT NULL DEFAULT '待审核',
            created_by INTEGER,
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (item_id) REFERENCES items(id),
            FOREIGN KEY (created_by) REFERENCES users(id)
        );

        CREATE TABLE IF NOT EXISTS approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            record_id INTEGER NOT NULL,
            approver_id INTEGER NOT NULL,
            level TEXT NOT NULL DEFAULT 'first' CHECK(level IN ('first', 'second')),
            action TEXT NOT NULL CHECK(action IN ('approved', 'rejected')),
            comment TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
            FOREIGN KEY (record_id) REFERENCES records(id),
            FOREIGN KEY (approver_id) REFERENCES users(id)
        );
    ''')
    conn.commit()

    # 兼容旧数据库: 添加可能缺失的列
    migrations = [
        "ALTER TABLE items ADD COLUMN value REAL NOT NULL DEFAULT 0",
        "ALTER TABLE records ADD COLUMN return_notes TEXT DEFAULT ''",
        "ALTER TABLE records ADD COLUMN created_by INTEGER",
    ]
    for m in migrations:
        try:
            conn.execute(m)
            conn.commit()
        except sqlite3.OperationalError:
            pass

    # 预置系统管理员
    existing = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()
    if not existing:
        conn.execute(
            "INSERT INTO users (username, password_hash, display_name, role) VALUES (?, ?, ?, ?)",
            ('admin', generate_password_hash('admin123'), '系统管理员', 'admin')
        )
        conn.commit()

    conn.close()


# ==================== 权限装饰器 ====================

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return jsonify({'error': '请先登录'}), 401
        return f(*args, **kwargs)
    return decorated


def require_role(*roles):
    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            if 'user_id' not in session:
                return jsonify({'error': '请先登录'}), 401
            if session.get('role') not in roles:
                return jsonify({'error': '权限不足'}), 403
            return f(*args, **kwargs)
        return decorated
    return decorator


def get_current_user():
    if 'user_id' not in session:
        return None
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id = ? AND is_active = 1", (session['user_id'],)).fetchone()
    conn.close()
    return user


# ==================== 辅助函数 ====================

def get_available_quantity(item_id, conn):
    item = conn.execute("SELECT total_quantity FROM items WHERE id = ?", (item_id,)).fetchone()
    if not item:
        return 0
    borrowed = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) FROM records WHERE item_id = ? AND status IN ('借出中', '逾期', '待审核', '待上级审核')",
        (item_id,)
    ).fetchone()[0]
    return item['total_quantity'] - borrowed


def update_overdue_status():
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
    if 'user_id' not in session:
        return render_template('index.html')
    return render_template('index.html')


# ==================== 认证 API ====================

@app.route('/auth/login', methods=['POST'])
def login():
    data = request.get_json()
    if not data or not data.get('username') or not data.get('password'):
        return jsonify({'error': '用户名和密码不能为空'}), 400

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE username = ?", (data['username'],)).fetchone()
    conn.close()

    if not user or not check_password_hash(user['password_hash'], data['password']):
        return jsonify({'error': '用户名或密码错误'}), 401

    if not user['is_active']:
        return jsonify({'error': '账号已被停用'}), 403

    session['user_id'] = user['id']
    session['username'] = user['username']
    session['display_name'] = user['display_name']
    session['role'] = user['role']

    return jsonify({
        'message': '登录成功',
        'user': {
            'id': user['id'],
            'username': user['username'],
            'display_name': user['display_name'],
            'role': user['role'],
        }
    })


@app.route('/auth/logout', methods=['POST'])
def logout():
    session.clear()
    return jsonify({'message': '已登出'})


@app.route('/auth/me', methods=['GET'])
@login_required
def me():
    user = get_current_user()
    if not user:
        return jsonify({'error': '用户不存在'}), 404
    return jsonify({
        'id': user['id'],
        'username': user['username'],
        'display_name': user['display_name'],
        'role': user['role'],
    })


@app.route('/auth/change_password', methods=['PUT'])
@login_required
def change_password():
    data = request.get_json()
    if not data or not data.get('old_password') or not data.get('new_password'):
        return jsonify({'error': '旧密码和新密码不能为空'}), 400
    if len(data['new_password']) < 6:
        return jsonify({'error': '新密码至少6位'}), 400

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (session['user_id'],)).fetchone()
    if not check_password_hash(user['password_hash'], data['old_password']):
        conn.close()
        return jsonify({'error': '旧密码错误'}), 400

    conn.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?",
        (generate_password_hash(data['new_password']), session['user_id'])
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '密码修改成功'})


# ==================== 用户管理 API（仅管理员） ====================

@app.route('/api/users', methods=['GET'])
@require_role('admin')
def list_users():
    conn = get_db()
    rows = conn.execute("SELECT id, username, display_name, role, is_active, created_at FROM users ORDER BY created_at DESC").fetchall()
    conn.close()
    return jsonify([{
        'id': r['id'],
        'username': r['username'],
        'display_name': r['display_name'],
        'role': r['role'],
        'is_active': r['is_active'],
        'created_at': r['created_at'],
    } for r in rows])


@app.route('/api/users', methods=['POST'])
@require_role('admin')
def create_user():
    data = request.get_json()
    required = ['username', 'password', 'role']
    for f in required:
        if not data.get(f):
            return jsonify({'error': f'字段 {f} 不能为空'}), 400

    if data['role'] not in ('admin', 'approver', 'senior_approver', 'user'):
        return jsonify({'error': '无效的角色类型'}), 400

    if len(data['password']) < 6:
        return jsonify({'error': '密码至少6位'}), 400

    if not re.match(r'^[a-zA-Z0-9_]+$', data['username']):
        return jsonify({'error': '用户名只能包含字母、数字和下划线'}), 400

    conn = get_db()
    existing = conn.execute("SELECT id FROM users WHERE username = ?", (data['username'],)).fetchone()
    if existing:
        conn.close()
        return jsonify({'error': '用户名已存在'}), 409

    conn.execute(
        "INSERT INTO users (username, password_hash, display_name, role) VALUES (?, ?, ?, ?)",
        (data['username'], generate_password_hash(data['password']),
         data.get('display_name', data['username']), data['role'])
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '用户创建成功'})


@app.route('/api/users/<int:user_id>/toggle', methods=['PUT'])
@require_role('admin')
def toggle_user(user_id):
    if user_id == session['user_id']:
        return jsonify({'error': '不能停用自己的账号'}), 400

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        conn.close()
        return jsonify({'error': '用户不存在'}), 404

    new_status = 0 if user['is_active'] else 1
    conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_status, user_id))
    conn.commit()
    conn.close()
    return jsonify({'message': '已启用' if new_status else '已停用', 'is_active': new_status})


@app.route('/api/users/<int:user_id>/reset_password', methods=['PUT'])
@require_role('admin')
def reset_password(user_id):
    data = request.get_json()
    new_password = data.get('new_password', '123456')
    if len(new_password) < 6:
        return jsonify({'error': '密码至少6位'}), 400

    conn = get_db()
    conn.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?",
        (generate_password_hash(new_password), user_id)
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '密码已重置'})


# ==================== 物品 API ====================

@app.route('/api/items', methods=['GET'])
@login_required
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
            'value': r['value'],
            'available_quantity': available,
            'created_at': r['created_at'],
        })
    conn.close()
    return jsonify(items)


@app.route('/api/items', methods=['POST'])
@require_role('admin', 'approver', 'senior_approver')
def add_item():
    data = request.get_json()
    if not data or not data.get('name'):
        return jsonify({'error': '物品名称不能为空'}), 400
    conn = get_db()
    conn.execute(
        "INSERT INTO items (name, category, location, total_quantity, value) VALUES (?, ?, ?, ?, ?)",
        (data['name'], data.get('category', ''), data.get('location', ''),
         int(data.get('total_quantity', 1)), float(data.get('value', 0)))
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '添加成功'})


@app.route('/api/items/<int:item_id>', methods=['PUT'])
@require_role('admin', 'approver', 'senior_approver')
def update_item(item_id):
    data = request.get_json()
    if not data:
        return jsonify({'error': '数据不能为空'}), 400
    conn = get_db()
    conn.execute(
        "UPDATE items SET name=?, category=?, location=?, total_quantity=?, value=? WHERE id=?",
        (data['name'], data.get('category', ''), data.get('location', ''),
         int(data.get('total_quantity', 1)), float(data.get('value', 0)), item_id)
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '更新成功'})


@app.route('/api/items/<int:item_id>', methods=['DELETE'])
@require_role('admin', 'approver', 'senior_approver')
def delete_item(item_id):
    conn = get_db()
    active = conn.execute(
        "SELECT COUNT(*) FROM records WHERE item_id = ? AND status IN ('借出中', '逾期', '待审核', '待上级审核')",
        (item_id,)
    ).fetchone()[0]
    if active > 0:
        conn.close()
        return jsonify({'error': '该物品有未归还或待审核的记录，无法删除'}), 400
    conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return jsonify({'message': '删除成功'})


# ==================== 借出申请 API（普通用户提交） ====================

@app.route('/api/records', methods=['POST'])
@login_required
def add_record():
    data = request.get_json()
    required = ['item_id', 'quantity', 'borrow_date', 'expected_return_date']
    for field in required:
        if not data.get(field):
            return jsonify({'error': f'字段 {field} 不能为空'}), 400

    if session.get('role') != 'user':
        return jsonify({'error': '仅普通用户可提交借出申请'}), 403

    conn = get_db()
    available = get_available_quantity(data['item_id'], conn)
    if int(data['quantity']) > available:
        conn.close()
        return jsonify({'error': f'可用数量不足（当前可用: {available}）'}), 400

    conn.execute(
        '''INSERT INTO records (item_id, borrower, contact, quantity,
           borrow_date, expected_return_date, reason, status, created_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, '待审核', ?)''',
        (data['item_id'], session.get('display_name', session.get('username')),
         data.get('contact', ''), int(data['quantity']),
         data['borrow_date'], data['expected_return_date'],
         data.get('reason', ''), session['user_id'])
    )
    conn.commit()
    conn.close()
    return jsonify({'message': '申请已提交，请等待审核'})


# ==================== 审批 API ====================

@app.route('/api/records/<int:record_id>/approve', methods=['PUT'])
@require_role('approver', 'admin')
def approve_record(record_id):
    """审核员审批（一级审批）"""
    data = request.get_json() or {}
    action = data.get('action', 'approved')  # 'approved' or 'rejected'
    comment = data.get('comment', '')

    if action not in ('approved', 'rejected'):
        return jsonify({'error': '无效的审批动作'}), 400

    conn = get_db()
    record = conn.execute("SELECT r.*, i.value FROM records r JOIN items i ON r.item_id = i.id WHERE r.id = ?", (record_id,)).fetchone()
    if not record:
        conn.close()
        return jsonify({'error': '记录不存在'}), 404

    if record['status'] != '待审核':
        conn.close()
        return jsonify({'error': '该记录当前状态不可审批'}), 400

    # 记录审批日志
    conn.execute(
        "INSERT INTO approvals (record_id, approver_id, level, action, comment) VALUES (?, ?, 'first', ?, ?)",
        (record_id, session['user_id'], action, comment)
    )

    if action == 'rejected':
        conn.execute("UPDATE records SET status = '已拒绝' WHERE id = ?", (record_id,))
        conn.commit()
        conn.close()
        return jsonify({'message': '申请已拒绝'})

    # 通过: 检查是否需要上级审核
    total_value = (record['value'] or 0) * record['quantity']
    if total_value >= APPROVAL_THRESHOLD:
        conn.execute("UPDATE records SET status = '待上级审核' WHERE id = ?", (record_id,))
        conn.commit()
        conn.close()
        return jsonify({'message': f'已通过初审，总金额 ¥{total_value:.2f} ≥ {APPROVAL_THRESHOLD}，需上级审核'})

    conn.execute("UPDATE records SET status = '借出中' WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()
    return jsonify({'message': '审批通过，物品已借出'})


@app.route('/api/records/<int:record_id>/senior-approve', methods=['PUT'])
@require_role('senior_approver', 'admin')
def senior_approve_record(record_id):
    """上级审核员审批（二级审批）"""
    data = request.get_json() or {}
    action = data.get('action', 'approved')
    comment = data.get('comment', '')

    if action not in ('approved', 'rejected'):
        return jsonify({'error': '无效的审批动作'}), 400

    conn = get_db()
    record = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
    if not record:
        conn.close()
        return jsonify({'error': '记录不存在'}), 404

    if record['status'] != '待上级审核':
        conn.close()
        return jsonify({'error': '该记录当前状态不可上级审批'}), 400

    conn.execute(
        "INSERT INTO approvals (record_id, approver_id, level, action, comment) VALUES (?, ?, 'second', ?, ?)",
        (record_id, session['user_id'], action, comment)
    )

    if action == 'rejected':
        conn.execute("UPDATE records SET status = '已拒绝' WHERE id = ?", (record_id,))
        conn.commit()
        conn.close()
        return jsonify({'message': '上级审批已拒绝'})

    conn.execute("UPDATE records SET status = '借出中' WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()
    return jsonify({'message': '上级审批通过，物品已借出'})


# ==================== 归还 API ====================

@app.route('/api/records/<int:record_id>/return', methods=['PUT'])
@require_role('admin', 'approver', 'senior_approver')
def return_record(record_id):
    data = request.get_json() or {}
    return_date = data.get('actual_return_date', date.today().isoformat())
    return_notes = data.get('return_notes', '')
    conn = get_db()
    conn.execute(
        "UPDATE records SET actual_return_date = ?, return_notes = ?, status = '已归还' WHERE id = ? AND status IN ('借出中', '逾期')",
        (return_date, return_notes, record_id)
    )
    conn.commit()
    # 查询归还记录
    record = conn.execute(
        "SELECT expected_return_date, actual_return_date FROM records WHERE id = ?",
        (record_id,)
    ).fetchone()
    conn.close()

    if not record:
        return jsonify({"error": "记录不存在"}), 404

    expected = record["expected_return_date"]
    actual = record["actual_return_date"]

    # 计算归还天数差
    from datetime import date as dt_date
    expected_date = dt_date.fromisoformat(expected)
    actual_date = dt_date.fromisoformat(actual)
    diff_days = (expected_date - actual_date).days

    if diff_days > 0:
        return_type = "early"
        message = f"物品提前归还，提前了 {diff_days} 天"
    elif diff_days == 0:
        return_type = "on_time"
        message = "物品按时归还"
    else:
        return_type = "overdue"
        abs_days = abs(diff_days)
        message = f"物品逾期归还，逾期了 {abs_days} 天"

    return jsonify({"message": message, "return_type": return_type, "diff_days": abs(diff_days) if diff_days < 0 else diff_days})


# ==================== 记录查询 API ====================

@app.route('/api/records', methods=['GET'])
@login_required
def list_records():
    item_id = request.args.get('item_id')
    status_filter = request.args.get('status')
    keyword = request.args.get('keyword', '').strip()

    sql = '''
        SELECT r.*, i.name as item_name, i.category as item_category, i.value as item_value
        FROM records r JOIN items i ON r.item_id = i.id
        WHERE 1=1
    '''
    params = []

    # 普通用户只能看自己的记录
    if session.get('role') == 'user':
        sql += ' AND r.created_by = ?'
        params.append(session['user_id'])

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

    conn = get_db()
    rows = conn.execute(sql, params).fetchall()
    records = [{
        'id': r['id'],
        'item_id': r['item_id'],
        'item_name': r['item_name'],
        'item_category': r['item_category'],
        'item_value': r['item_value'],
        'borrower': r['borrower'],
        'contact': r['contact'],
        'quantity': r['quantity'],
        'borrow_date': r['borrow_date'],
        'expected_return_date': r['expected_return_date'],
        'actual_return_date': r['actual_return_date'],
        'reason': r['reason'],
        'status': r['status'],
        'return_notes': r['return_notes'],
        'created_by': r['created_by'],
        'created_at': r['created_at'],
    } for r in rows]
    conn.close()
    return jsonify(records)


@app.route('/api/records/<int:record_id>', methods=['PUT'])
@require_role('admin', 'approver', 'senior_approver')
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
@require_role('admin')
def delete_record(record_id):
    conn = get_db()
    conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()
    return jsonify({'message': '删除成功'})


# ==================== 审批日志 API ====================

@app.route('/api/approvals/<int:record_id>', methods=['GET'])
@login_required
def get_approvals(record_id):
    conn = get_db()
    rows = conn.execute('''
        SELECT a.*, u.display_name as approver_name, u.role as approver_role
        FROM approvals a JOIN users u ON a.approver_id = u.id
        WHERE a.record_id = ? ORDER BY a.created_at ASC
    ''', (record_id,)).fetchall()
    conn.close()
    return jsonify([{
        'id': r['id'],
        'record_id': r['record_id'],
        'approver_id': r['approver_id'],
        'approver_name': r['approver_name'],
        'approver_role': r['approver_role'],
        'level': r['level'],
        'action': r['action'],
        'comment': r['comment'],
        'created_at': r['created_at'],
    } for r in rows])


# ==================== 统计 API ====================

@app.route('/api/stats', methods=['GET'])
@login_required
def get_stats():
    update_overdue_status()
    conn = get_db()

    role = session.get('role')
    user_id = session['user_id']

    if role == 'user':
        total_items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        total_borrowed = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM records WHERE created_by = ? AND status IN ('借出中', '逾期')",
            (user_id,)
        ).fetchone()[0]
        total_overdue = conn.execute(
            "SELECT COUNT(*) FROM records WHERE created_by = ? AND status = '逾期'",
            (user_id,)
        ).fetchone()[0]
        total_pending = conn.execute(
            "SELECT COUNT(*) FROM records WHERE created_by = ? AND status IN ('待审核', '待上级审核')",
            (user_id,)
        ).fetchone()[0]
        total_returned = conn.execute(
            "SELECT COUNT(*) FROM records WHERE created_by = ? AND status = '已归还'",
            (user_id,)
        ).fetchone()[0]
        conn.close()
        return jsonify({
            'total_items': total_items,
            'total_borrowed': total_borrowed,
            'total_overdue': total_overdue,
            'total_pending': total_pending,
            'total_returned': total_returned,
        })

    # 管理员/审核员: 看全部
    total_items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    total_borrowed = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) FROM records WHERE status IN ('借出中', '逾期')"
    ).fetchone()[0]
    total_overdue = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status = '逾期'"
    ).fetchone()[0]
    total_pending = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status IN ('待审核', '待上级审核')"
    ).fetchone()[0]
    total_returned = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status = '已归还'"
    ).fetchone()[0]
    conn.close()
    return jsonify({
        'total_items': total_items,
        'total_borrowed': total_borrowed,
        'total_overdue': total_overdue,
        'total_pending': total_pending,
        'total_returned': total_returned,
    })


if __name__ == '__main__':
    init_db()
    app.run(debug=True, host='0.0.0.0', port=5000)
