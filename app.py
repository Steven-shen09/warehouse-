import sqlite3
import os
import re
from datetime import datetime, date, timedelta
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


# ==================== Jinja2 模板过滤器 ====================

@app.template_filter('status_badge')
def status_badge_filter(status):
    return {
        '待审核': 'badge-pending', '待上级审核': 'badge-senior',
        '借出中': 'badge-borrowed', '逾期': 'badge-overdue',
        '已归还': 'badge-returned', '已拒绝': 'badge-rejected',
    }.get(status, 'badge-rejected')


@app.template_filter('role_name')
def role_name_filter(role):
    return {
        'admin': '系统管理员', 'approver': '审核员',
        'senior_approver': '上级审核员', 'user': '普通用户',
    }.get(role, role)


@app.template_filter('role_badge')
def role_badge_filter(role):
    return {
        'admin': 'badge-role-admin', 'approver': 'badge-role-approver',
        'senior_approver': 'badge-role-senior-approver', 'user': 'badge-role-user',
    }.get(role, 'badge-rejected')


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


# ==================== HTMX 路由（服务端渲染） ====================

@app.route('/htmx/items')
@login_required
def htmx_items_list():
    keyword = request.args.get('keyword', '').strip()
    category = request.args.get('category', '').strip()
    role = session.get('role', 'user')
    can_edit = role in ('admin', 'approver', 'senior_approver')
    is_user = role == 'user'

    conn = get_db()
    rows = conn.execute("SELECT * FROM items ORDER BY created_at DESC").fetchall()
    items = []
    cats = set()
    total_qty = 0
    available_total = 0
    for r in rows:
        available = get_available_quantity(r['id'], conn)
        items.append({
            'id': r['id'], 'name': r['name'], 'category': r['category'],
            'location': r['location'], 'total_quantity': r['total_quantity'],
            'value': r['value'], 'available_quantity': available,
            'created_at': r['created_at'],
        })
        if r['category']:
            cats.add(r['category'])
        total_qty += r['total_quantity']
        available_total += available
    conn.close()

    # 筛选
    if keyword:
        kw = keyword.lower()
        items = [i for i in items if kw in i['name'].lower()]
    if category:
        items = [i for i in items if i['category'] == category]

    borrowed = total_qty - available_total
    stats = {'total': len(items), 'total_qty': total_qty, 'available': available_total, 'borrowed': borrowed}

    return render_template('_items_page.html',
                           items=items, categories=sorted(cats),
                           can_edit=can_edit, is_user=is_user, stats=stats)


@app.route('/htmx/items/new')
@login_required
def htmx_item_new_form():
    return render_template('_item_form.html', item=None, error=None)


@app.route('/htmx/items/<int:item_id>/edit')
@login_required
def htmx_item_edit_form(item_id):
    conn = get_db()
    r = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    conn.close()
    if not r:
        return '<div class="alert alert-danger">物品不存在</div>'
    item = {
        'id': r['id'], 'name': r['name'], 'category': r['category'],
        'location': r['location'], 'total_quantity': r['total_quantity'], 'value': r['value'],
    }
    return render_template('_item_form.html', item=item, error=None)


@app.route('/htmx/items/<int:item_id>/borrow')
@login_required
def htmx_borrow_form(item_id):
    conn = get_db()
    r = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if not r:
        conn.close()
        return '<div class="alert alert-danger">物品不存在</div>'
    available = get_available_quantity(item_id, conn)
    conn.close()
    today = date.today().isoformat()
    default_return = (date.today() + timedelta(days=7)).isoformat()
    item = {'id': r['id'], 'name': r['name'], 'value': r['value'], 'available_quantity': available}
    return render_template('_borrow_form.html', item=item, today=today, default_return=default_return, error=None)


@app.route('/htmx/items', methods=['POST'])
@login_required
def htmx_item_create():
    role = session.get('role', 'user')
    if role not in ('admin', 'approver', 'senior_approver'):
        return '<div class="alert alert-danger">权限不足</div>'

    name = request.form.get('name', '').strip()
    if not name:
        return render_template('_item_form.html', item=None, error='物品名称不能为空')

    conn = get_db()
    conn.execute(
        "INSERT INTO items (name, category, location, total_quantity, value) VALUES (?, ?, ?, ?, ?)",
        (name, request.form.get('category', ''), request.form.get('location', ''),
         int(request.form.get('total_quantity', 1)), float(request.form.get('value', 0)))
    )
    conn.commit()
    conn.close()
    return hx_refresh('/htmx/items')


@app.route('/htmx/items/<int:item_id>', methods=['PUT'])
@login_required
def htmx_item_update(item_id):
    role = session.get('role', 'user')
    if role not in ('admin', 'approver', 'senior_approver'):
        return '<div class="alert alert-danger">权限不足</div>'

    name = request.form.get('name', '').strip()
    if not name:
        return '<div class="alert alert-danger">物品名称不能为空</div>'

    conn = get_db()
    conn.execute(
        "UPDATE items SET name=?, category=?, location=?, total_quantity=?, value=? WHERE id=?",
        (name, request.form.get('category', ''), request.form.get('location', ''),
         int(request.form.get('total_quantity', 1)), float(request.form.get('value', 0)), item_id)
    )
    conn.commit()
    conn.close()
    return hx_refresh('/htmx/items')


@app.route('/htmx/items/<int:item_id>', methods=['DELETE'])
@login_required
def htmx_item_delete(item_id):
    role = session.get('role', 'user')
    if role not in ('admin', 'approver', 'senior_approver'):
        return '<div class="text-danger">权限不足</div>'

    conn = get_db()
    active = conn.execute(
        "SELECT COUNT(*) FROM records WHERE item_id = ? AND status IN ('借出中', '逾期', '待审核', '待上级审核')",
        (item_id,)
    ).fetchone()[0]
    if active > 0:
        conn.close()
        return '<div class="alert alert-danger">该物品有未归还或待审核的记录，无法删除</div>'
    conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    conn.commit()
    conn.close()
    return htmx_items_list()  # 刷新列表


@app.route('/htmx/items/<int:item_id>/borrow', methods=['POST'])
@login_required
def htmx_item_borrow(item_id):
    if session.get('role') != 'user':
        return '<div class="alert alert-danger">仅普通用户可提交借出申请</div>'

    quantity = int(request.form.get('quantity', 0))
    borrow_date = request.form.get('borrow_date', '')
    expected_return = request.form.get('expected_return_date', '')

    if quantity < 1 or not borrow_date or not expected_return:
        return '<div class="alert alert-danger">请填写完整信息</div>'

    conn = get_db()
    available = get_available_quantity(item_id, conn)
    if quantity > available:
        conn.close()
        return f'<div class="alert alert-danger">可用数量不足（当前可用: {available}）</div>'

    conn.execute(
        '''INSERT INTO records (item_id, borrower, contact, quantity,
           borrow_date, expected_return_date, reason, status, created_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, '待审核', ?)''',
        (item_id, session.get('display_name', session.get('username')),
         request.form.get('contact', ''), quantity,
         borrow_date, expected_return,
         request.form.get('reason', ''), session['user_id'])
    )
    conn.commit()
    conn.close()

    return '''<script>
  (function(){
    var m = bootstrap.Modal.getInstance(document.getElementById('genericModal'));
    if(m) m.hide();
    htmx.ajax('GET', '/htmx/items', {target:'#mainContent', swap:'innerHTML'});
    alert('申请已提交，请等待审核');
  })();
</script>'''


@app.route('/htmx/items/batch-borrow-form')
@login_required
def htmx_batch_borrow_form():
    if session.get('role') != 'user':
        return '<div class="alert alert-danger">仅普通用户可提交借出申请</div>'

    item_ids = request.args.getlist('item_ids')
    item_ids = [int(x) for x in item_ids if x.isdigit()]
    if not item_ids:
        return '<div class="alert alert-warning">请至少选择一个物品</div>'

    conn = get_db()
    placeholders = ','.join('?' * len(item_ids))
    rows = conn.execute(f"SELECT * FROM items WHERE id IN ({placeholders})", item_ids).fetchall()
    items = []
    for r in rows:
        available = get_available_quantity(r['id'], conn)
        if available > 0:
            items.append({
                'id': r['id'], 'name': r['name'],
                'value': r['value'], 'available_quantity': available,
                'default_qty': 1,
            })
    conn.close()

    if not items:
        return '<div class="alert alert-warning">所选物品均已无可借数量</div>'

    today_dt = date.today()
    default_return = (today_dt + timedelta(days=7)).isoformat()
    return render_template('_batch_borrow_form.html', items=items, today=today_dt.isoformat(), default_return=default_return, error=None)


@app.route('/htmx/items/batch-borrow', methods=['POST'])
@login_required
def htmx_batch_borrow():
    if session.get('role') != 'user':
        return '<div class="alert alert-danger">仅普通用户可提交借出申请</div>'

    item_ids = request.form.getlist('item_ids')
    borrow_date = request.form.get('borrow_date', '')
    expected_return = request.form.get('expected_return_date', '')
    reason = request.form.get('reason', '')

    if not item_ids or not borrow_date or not expected_return:
        return '<div class="alert alert-danger">请填写完整信息</div>'

    conn = get_db()
    errors = []
    created = 0

    for iid_str in item_ids:
        if not iid_str.isdigit():
            continue
        iid = int(iid_str)
        qty = int(request.form.get(f'qty_{iid}', 1))
        if qty < 1:
            continue

        available = get_available_quantity(iid, conn)
        if qty > available:
            item = conn.execute("SELECT name FROM items WHERE id = ?", (iid,)).fetchone()
            errors.append(f'"{item["name"]}" 可用数量不足（当前可用: {available}）')
            continue

        conn.execute(
            '''INSERT INTO records (item_id, borrower, contact, quantity,
               borrow_date, expected_return_date, reason, status, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, '待审核', ?)''',
            (iid, session.get('display_name', session.get('username')),
             '', qty, borrow_date, expected_return, reason, session['user_id'])
        )
        created += 1

    conn.commit()
    conn.close()

    if created > 0:
        msg = f'成功提交 {created} 个借出申请'
        if errors:
            msg += '；' + '；'.join(errors)
        return f'''<script>
  (function(){{
    var m = bootstrap.Modal.getInstance(document.getElementById('genericModal'));
    if(m) m.hide();
    htmx.ajax('GET', '/htmx/items', {{target:'#mainContent', swap:'innerHTML'}});
    alert('{msg}');
  }})();
</script>'''
    else:
        error_html = '；'.join(errors) if errors else '提交失败，请重试'
        return f'<div class="alert alert-danger">{error_html}</div>'


# ==================== HTMX 记录列表 & 操作 ====================

def hx_refresh(url):
    """返回关闭模态框并刷新目标URL的脚本"""
    return f'<script>(function(){{var m=bootstrap.Modal.getInstance(document.getElementById("genericModal"));if(m)m.hide();htmx.ajax("GET","{url}",{{target:"#mainContent",swap:"innerHTML"}});}})()</script>'


@app.route('/htmx/records')
@login_required
def htmx_records_list():
    update_overdue_status()
    keyword = request.args.get('keyword', '').strip()
    status_filter = request.args.get('status', '').strip()
    mode = request.args.get('mode', '')  # 'my' 表示查看自己的记录

    role = session.get('role', 'user')
    is_my = mode == 'my' or role == 'user'
    can_approve_first = role in ('approver', 'admin')
    can_approve_second = role in ('senior_approver', 'admin')
    can_return = role in ('admin', 'approver', 'senior_approver')
    is_admin = role == 'admin'

    sql = '''SELECT r.*, i.name as item_name, i.category as item_category, i.value as item_value
             FROM records r JOIN items i ON r.item_id = i.id WHERE 1=1'''
    params = []

    if role == 'user':
        sql += ' AND r.created_by = ?'
        params.append(session['user_id'])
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
    conn.close()

    records = [{
        'id': r['id'], 'item_id': r['item_id'], 'item_name': r['item_name'],
        'item_category': r['item_category'], 'item_value': r['item_value'],
        'borrower': r['borrower'], 'contact': r['contact'],
        'quantity': r['quantity'], 'borrow_date': r['borrow_date'],
        'expected_return_date': r['expected_return_date'],
        'actual_return_date': r['actual_return_date'],
        'reason': r['reason'], 'status': r['status'],
        'return_notes': r['return_notes'], 'created_by': r['created_by'],
        'created_at': r['created_at'],
    } for r in rows]

    all_status = ['待审核', '待上级审核', '借出中', '逾期', '已归还', '已拒绝']
    url = f'/htmx/records?keyword={keyword}&status={status_filter}'
    if is_my and role == 'user':
        url = f'/htmx/records?mode=my&keyword={keyword}&status={status_filter}'

    return render_template('_records_list.html', records=records, is_my=is_my or role == 'user',
                           all_status=all_status, cur_status=status_filter, keyword=keyword, url=url,
                           can_approve_first=can_approve_first, can_approve_second=can_approve_second,
                           can_return=can_return, is_admin=is_admin)


@app.route('/htmx/records/<int:record_id>/return-form')
@login_required
def htmx_return_form(record_id):
    conn = get_db()
    r = conn.execute("SELECT expected_return_date, quantity FROM records WHERE id = ?", (record_id,)).fetchone()
    conn.close()
    if not r:
        return '<div class="alert alert-danger">记录不存在</div>'
    today = date.today().isoformat()
    return render_template('_return_form.html', record_id=record_id,
                           expected_date=r['expected_return_date'], today=today, error=None,
                           max_qty=r['quantity'])


@app.route('/htmx/records/<int:record_id>/return', methods=['PUT'])
@require_role('admin', 'approver', 'senior_approver')
def htmx_return_record(record_id):
    data = request.form
    return_date = data.get('actual_return_date', date.today().isoformat())
    return_notes = data.get('return_notes', '')
    return_qty_str = data.get('return_qty', '')

    conn = get_db()
    record = conn.execute(
        "SELECT * FROM records WHERE id = ? AND status IN ('借出中', '逾期')", (record_id,)
    ).fetchone()
    if not record:
        conn.close()
        return '<div class="alert alert-danger">记录不存在或状态不可归还</div>'

    current_qty = record['quantity']
    return_qty = int(return_qty_str) if return_qty_str and return_qty_str.isdigit() else current_qty

    if return_qty <= 0 or return_qty > current_qty:
        conn.close()
        return '<div class="alert alert-danger">无效的归还数量</div>'

    if return_qty >= current_qty:
        conn.execute(
            "UPDATE records SET actual_return_date = ?, return_notes = ?, status = '已归还' WHERE id = ?",
            (return_date, return_notes, record_id)
        )
    else:
        remaining_qty = current_qty - return_qty
        conn.execute(
            "UPDATE records SET quantity = ?, return_notes = ? WHERE id = ?",
            (remaining_qty, return_notes, record_id)
        )
        conn.execute(
            '''INSERT INTO records (item_id, borrower, contact, quantity,
               borrow_date, expected_return_date, actual_return_date, reason,
               return_notes, status, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '已归还', ?)''',
            (record['item_id'], record['borrower'], record['contact'],
             return_qty, record['borrow_date'], record['expected_return_date'],
             return_date, record['reason'], return_notes,
             record['created_by'])
        )

    conn.commit()
    conn.close()

    expected = record['expected_return_date']
    actual = return_date
    expected_date_obj = date.fromisoformat(expected)
    actual_date_obj = date.fromisoformat(actual)
    diff_days = (expected_date_obj - actual_date_obj).days
    if diff_days > 0:
        msg = f'物品提前归还，提前了 {diff_days} 天'
    elif diff_days == 0:
        msg = '物品按时归还'
    else:
        msg = f'物品逾期归还，逾期了 {abs(diff_days)} 天'

    return f'''<script>
  (function(){{
    var m=bootstrap.Modal.getInstance(document.getElementById('genericModal'));if(m)m.hide();
    alert('{msg}');
    htmx.ajax('GET','/htmx/records',{{target:'#mainContent',swap:'innerHTML'}});
  }})();
</script>'''


@app.route('/htmx/records/<int:record_id>/approve', methods=['PUT'])
@require_role('approver', 'admin')
def htmx_approve_first(record_id):
    conn = get_db()
    record = conn.execute("SELECT r.*, i.value FROM records r JOIN items i ON r.item_id = i.id WHERE r.id = ?", (record_id,)).fetchone()
    if not record:
        conn.close()
        return '<div class="alert alert-danger">记录不存在</div>'
    if record['status'] != '待审核':
        conn.close()
        return '<div class="alert alert-danger">该记录当前状态不可审批</div>'
    conn.execute(
        "INSERT INTO approvals (record_id, approver_id, level, action, comment) VALUES (?, ?, 'first', 'approved', '')",
        (record_id, session['user_id'])
    )
    total_value = (record['value'] or 0) * record['quantity']
    if total_value >= 5000:
        conn.execute("UPDATE records SET status = '待上级审核' WHERE id = ?", (record_id,))
        conn.commit()
        conn.close()
        msg = f'已通过初审，总金额 ¥{total_value:.2f} ≥ 5000，需上级审核'
    else:
        conn.execute("UPDATE records SET status = '借出中' WHERE id = ?", (record_id,))
        conn.commit()
        conn.close()
        msg = '审批通过，物品已借出'
    return f'''<script>
  (function(){{
    alert('{msg}');
    htmx.ajax('GET','/htmx/pending-approval',{{target:'#mainContent',swap:'innerHTML'}});
  }})();
</script>'''


@app.route('/htmx/records/<int:record_id>/senior-approve', methods=['PUT'])
@require_role('senior_approver', 'admin')
def htmx_approve_second(record_id):
    conn = get_db()
    record = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
    if not record:
        conn.close()
        return '<div class="alert alert-danger">记录不存在</div>'
    if record['status'] != '待上级审核':
        conn.close()
        return '<div class="alert alert-danger">该记录当前状态不可审批</div>'
    conn.execute(
        "INSERT INTO approvals (record_id, approver_id, level, action, comment) VALUES (?, ?, 'second', 'approved', '')",
        (record_id, session['user_id'])
    )
    conn.execute("UPDATE records SET status = '借出中' WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()
    return '''<script>
  (function(){
    alert('上级审批通过，物品已借出');
    htmx.ajax('GET','/htmx/pending-senior',{target:'#mainContent',swap:'innerHTML'});
  })();
</script>'''


@app.route('/htmx/records/<int:record_id>/reject', methods=['PUT'])
@require_role('approver', 'senior_approver', 'admin')
def htmx_reject_record(record_id):
    level = request.args.get('level', 'first')
    from_page = request.args.get('from', 'records')
    comment = request.form.get('comment', '')
    role = session.get('role', 'user')

    if level == 'second' and role not in ('senior_approver', 'admin'):
        return '<div class="alert alert-danger">权限不足</div>'
    if level == 'first' and role not in ('approver', 'admin'):
        return '<div class="alert alert-danger">权限不足</div>'

    conn = get_db()
    record = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
    if not record:
        conn.close()
        return '<div class="alert alert-danger">记录不存在</div>'
    expected_status = '待上级审核' if level == 'second' else '待审核'
    if record['status'] != expected_status:
        conn.close()
        return '<div class="alert alert-danger">该记录当前状态不可拒绝</div>'

    conn.execute(
        "INSERT INTO approvals (record_id, approver_id, level, action, comment) VALUES (?, ?, ?, 'rejected', ?)",
        (record_id, session['user_id'], level, comment)
    )
    conn.execute("UPDATE records SET status = '已拒绝' WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()

    refresh_map = {'pending-approval': '/htmx/pending-approval', 'pending-senior': '/htmx/pending-senior'}
    refresh_url = refresh_map.get(from_page, '/htmx/records')
    return hx_refresh(refresh_url)


@app.route('/htmx/records/<int:record_id>/reject-form')
@login_required
def htmx_reject_form(record_id):
    level = request.args.get('level', 'first')
    from_page = request.args.get('from', 'records')
    return render_template('_reject_form.html', record_id=record_id, level=level, from_page=from_page, error=None)


@app.route('/htmx/records/<int:record_id>/approvals')
@login_required
def htmx_approval_history(record_id):
    conn = get_db()
    rows = conn.execute('''
        SELECT a.*, u.display_name as approver_name, u.role as approver_role
        FROM approvals a JOIN users u ON a.approver_id = u.id
        WHERE a.record_id = ? ORDER BY a.created_at ASC
    ''', (record_id,)).fetchall()
    conn.close()
    approvals = [{
        'id': r['id'], 'record_id': r['record_id'],
        'approver_id': r['approver_id'], 'approver_name': r['approver_name'],
        'approver_role': r['approver_role'], 'level': r['level'],
        'action': r['action'], 'comment': r['comment'],
        'created_at': r['created_at'],
    } for r in rows]
    return render_template('_approval_history.html', record_id=record_id, approvals=approvals)


@app.route('/htmx/records/<int:record_id>', methods=['DELETE'])
@require_role('admin')
def htmx_delete_record(record_id):
    conn = get_db()
    conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
    conn.commit()
    conn.close()
    return hx_refresh('/htmx/records')


@app.route('/htmx/pending-approval')
@login_required
def htmx_pending_approval():
    update_overdue_status()
    role = session.get('role', 'user')
    if role not in ('approver', 'admin'):
        return '<div class="alert alert-danger">权限不足</div>'
    conn = get_db()
    rows = conn.execute('''
        SELECT r.*, i.name as item_name, i.category as item_category, i.value as item_value
        FROM records r JOIN items i ON r.item_id = i.id
        WHERE r.status = '待审核' ORDER BY r.created_at ASC
    ''').fetchall()
    conn.close()
    records = [{
        'id': r['id'], 'borrower': r['borrower'],
        'item_name': r['item_name'], 'item_category': r['item_category'],
        'item_value': r['item_value'], 'quantity': r['quantity'],
        'borrow_date': r['borrow_date'], 'expected_return_date': r['expected_return_date'],
        'reason': r['reason'], 'status': r['status'],
    } for r in rows]
    return render_template('_pending_list.html', records=records)


@app.route('/htmx/pending-senior')
@login_required
def htmx_pending_senior():
    update_overdue_status()
    role = session.get('role', 'user')
    if role not in ('senior_approver', 'admin'):
        return '<div class="alert alert-danger">权限不足</div>'
    conn = get_db()
    rows = conn.execute('''
        SELECT r.*, i.name as item_name, i.value as item_value
        FROM records r JOIN items i ON r.item_id = i.id
        WHERE r.status = '待上级审核' ORDER BY r.created_at ASC
    ''').fetchall()
    conn.close()
    records = [{
        'id': r['id'], 'borrower': r['borrower'],
        'item_name': r['item_name'], 'item_value': r['item_value'],
        'quantity': r['quantity'],
        'borrow_date': r['borrow_date'], 'expected_return_date': r['expected_return_date'],
        'reason': r['reason'], 'status': r['status'],
    } for r in rows]
    return render_template('_pending_senior.html', records=records)


# ==================== HTMX 用户管理 ====================

@app.route('/htmx/users')
@require_role('admin')
def htmx_users_list():
    conn = get_db()
    rows = conn.execute("SELECT id, username, display_name, role, is_active, created_at FROM users ORDER BY created_at DESC").fetchall()
    conn.close()
    users = [{
        'id': r['id'], 'username': r['username'],
        'display_name': r['display_name'], 'role': r['role'],
        'is_active': r['is_active'], 'created_at': r['created_at'],
    } for r in rows]
    return render_template('_users_list.html', users=users, current_user_id=session['user_id'])


@app.route('/htmx/users/new-form')
@require_role('admin')
def htmx_user_new_form():
    return render_template('_user_form.html', reset_mode=False, error=None, role_map={'admin': '系统管理员', 'approver': '审核员', 'senior_approver': '上级审核员', 'user': '普通用户'})


@app.route('/htmx/users', methods=['POST'])
@require_role('admin')
def htmx_user_create():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    role = request.form.get('role', 'user')

    if not username or not password:
        return render_template('_user_form.html', reset_mode=False, error='用户名和密码不能为空', role_map={'admin': '系统管理员', 'approver': '审核员', 'senior_approver': '上级审核员', 'user': '普通用户'})
    if len(password) < 6:
        return render_template('_user_form.html', reset_mode=False, error='密码至少6位', role_map={'admin': '系统管理员', 'approver': '审核员', 'senior_approver': '上级审核员', 'user': '普通用户'})
    if not re.match(r'^[a-zA-Z0-9_]+$', username):
        return render_template('_user_form.html', reset_mode=False, error='用户名只能包含字母、数字和下划线', role_map={'admin': '系统管理员', 'approver': '审核员', 'senior_approver': '上级审核员', 'user': '普通用户'})

    conn = get_db()
    existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if existing:
        conn.close()
        return render_template('_user_form.html', reset_mode=False, error='用户名已存在', role_map={'admin': '系统管理员', 'approver': '审核员', 'senior_approver': '上级审核员', 'user': '普通用户'})
    conn.execute(
        "INSERT INTO users (username, password_hash, display_name, role) VALUES (?, ?, ?, ?)",
        (username, generate_password_hash(password), request.form.get('display_name', username), role)
    )
    conn.commit()
    conn.close()
    return hx_refresh('/htmx/users')


@app.route('/htmx/users/<int:user_id>/toggle', methods=['PUT'])
@require_role('admin')
def htmx_user_toggle(user_id):
    if user_id == session['user_id']:
        return '<div class="alert alert-danger">不能停用自己的账号</div>'
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not user:
        conn.close()
        return '<div class="alert alert-danger">用户不存在</div>'
    new_status = 0 if user['is_active'] else 1
    conn.execute("UPDATE users SET is_active = ? WHERE id = ?", (new_status, user_id))
    conn.commit()
    conn.close()
    return hx_refresh('/htmx/users')


@app.route('/htmx/users/<int:user_id>/reset-form')
@require_role('admin')
def htmx_user_reset_form(user_id):
    conn = get_db()
    user = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
    conn.close()
    if not user:
        return '<div class="alert alert-danger">用户不存在</div>'
    return render_template('_user_form.html', reset_mode=True, user_id=user_id,
                           username=user['username'], error=None, role_map={'admin': '系统管理员', 'approver': '审核员', 'senior_approver': '上级审核员', 'user': '普通用户'})


@app.route('/htmx/users/<int:user_id>/reset-password', methods=['PUT'])
@require_role('admin')
def htmx_user_reset_password(user_id):
    new_password = request.form.get('new_password', '123456')
    if len(new_password) < 6:
        conn = get_db()
        user = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
        conn.close()
        return render_template('_user_form.html', reset_mode=True, user_id=user_id,
                               username=user['username'] if user else '', error='密码至少6位', role_map={'admin': '系统管理员', 'approver': '审核员', 'senior_approver': '上级审核员', 'user': '普通用户'})
    conn = get_db()
    conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                 (generate_password_hash(new_password), user_id))
    conn.commit()
    conn.close()
    return hx_refresh('/htmx/users')


# ==================== HTMX 统计 ====================

@app.route('/htmx/stats')
@login_required
def htmx_stats():
    update_overdue_status()
    conn = get_db()
    role = session.get('role')
    user_id = session['user_id']

    if role == 'user':
        total_items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        total_borrowed = conn.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM records WHERE created_by = ? AND status IN ('借出中', '逾期')",
            (user_id,)).fetchone()[0]
        total_overdue = conn.execute(
            "SELECT COUNT(*) FROM records WHERE created_by = ? AND status = '逾期'",
            (user_id,)).fetchone()[0]
        total_pending = conn.execute(
            "SELECT COUNT(*) FROM records WHERE created_by = ? AND status IN ('待审核', '待上级审核')",
            (user_id,)).fetchone()[0]
        total_returned = conn.execute(
            "SELECT COUNT(*) FROM records WHERE created_by = ? AND status = '已归还'",
            (user_id,)).fetchone()[0]
        conn.close()
        return render_template('_stats_view.html', stats={
            'total_items': total_items, 'total_borrowed': total_borrowed,
            'total_overdue': total_overdue, 'total_pending': total_pending,
            'total_returned': total_returned,
        })

    total_items = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    total_borrowed = conn.execute(
        "SELECT COALESCE(SUM(quantity), 0) FROM records WHERE status IN ('借出中', '逾期')").fetchone()[0]
    total_overdue = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status = '逾期'").fetchone()[0]
    total_pending = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status IN ('待审核', '待上级审核')").fetchone()[0]
    total_returned = conn.execute(
        "SELECT COUNT(*) FROM records WHERE status = '已归还'").fetchone()[0]
    conn.close()
    return render_template('_stats_view.html', stats={
        'total_items': total_items, 'total_borrowed': total_borrowed,
        'total_overdue': total_overdue, 'total_pending': total_pending,
        'total_returned': total_returned,
    })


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
