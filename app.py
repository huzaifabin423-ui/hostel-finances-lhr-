from flask import Flask, render_template, request, redirect, url_for, session, jsonify, flash
from database import init_db, get_db
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime, date
from functools import wraps
import sqlite3, os, math

app = Flask(__name__)
app.secret_key = 'hostel-finance-secret-2024'
RESET_PASSWORD = 'RESET@2024'
init_db()

# ── Helper Functions ──────────────────────────────────────────────────────────

def get_shared_with_names(db, expense_id):
    rows = db.execute(
        'SELECT u.display_name FROM expense_shared_with esw JOIN users u ON esw.user_id=u.id WHERE esw.expense_id=?',
        (expense_id,)
    ).fetchall()
    return [r['display_name'] for r in rows]

def get_shared_with_ids(db, expense_id):
    rows = db.execute('SELECT user_id FROM expense_shared_with WHERE expense_id=?', (expense_id,)).fetchall()
    return [r['user_id'] for r in rows]

def create_splits(db, expense_id, paid_by_uid, amount, shared_user_ids):
    db.execute('DELETE FROM shared_splits WHERE expense_id=?', (expense_id,))
    all_people = list(set(shared_user_ids + [paid_by_uid]))
    n = len(all_people)
    if n < 2:
        return
    each = round(amount / n, 2)
    for uid in all_people:
        if uid != paid_by_uid:
            db.execute(
                'INSERT INTO shared_splits (expense_id, paid_by_user_id, owed_by_user_id, split_amount) VALUES (?,?,?,?)',
                (expense_id, paid_by_uid, uid, each)
            )

def build_net_settlements(db, uid):
    """Return net balance list for uid vs every other user, payment-aware."""
    user        = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    my_name     = user['display_name'].lower()
    my_username = user['username'].lower()
    result      = []
    for u2 in db.execute('SELECT * FROM users WHERE id!=?', (uid,)).fetchall():
        uname = u2['display_name'].lower()
        i_owe_them = db.execute(
            "SELECT COALESCE(SUM(amount),0) as s FROM debts WHERE user_id=? AND LOWER(person_name)=? AND direction='i_owe' AND settled=0",
            (uid, uname)
        ).fetchone()['s']
        they_owe_me = db.execute(
            "SELECT COALESCE(SUM(amount),0) as s FROM debts WHERE user_id=? AND LOWER(person_name)=? AND direction='they_owe' AND settled=0",
            (uid, uname)
        ).fetchone()['s']
        they_said_i_owe = db.execute(
            "SELECT COALESCE(SUM(amount),0) as s FROM debts WHERE user_id=? AND (LOWER(person_name)=? OR LOWER(person_name)=?) AND direction='they_owe' AND settled=0",
            (u2['id'], my_name, my_username)
        ).fetchone()['s']
        they_said_they_owe = db.execute(
            "SELECT COALESCE(SUM(amount),0) as s FROM debts WHERE user_id=? AND (LOWER(person_name)=? OR LOWER(person_name)=?) AND direction='i_owe' AND settled=0",
            (u2['id'], my_name, my_username)
        ).fetchone()['s']
        splits_net_to_me = db.execute(
            '''SELECT COALESCE(SUM(ss.split_amount),0) as s FROM shared_splits ss
               JOIN expenses e ON ss.expense_id=e.id
               WHERE ss.paid_by_user_id=? AND ss.owed_by_user_id=? AND ss.settled=0''',
            (uid, u2['id'])
        ).fetchone()['s']
        splits_net_i_owe = db.execute(
            '''SELECT COALESCE(SUM(ss.split_amount),0) as s FROM shared_splits ss
               JOIN expenses e ON ss.expense_id=e.id
               WHERE ss.paid_by_user_id=? AND ss.owed_by_user_id=? AND ss.settled=0''',
            (u2['id'], uid)
        ).fetchone()['s']
        payments_i_made = db.execute(
            'SELECT COALESCE(SUM(amount),0) as s FROM settlement_payments WHERE from_user_id=? AND to_user_id=?',
            (uid, u2['id'])
        ).fetchone()['s']
        payments_they_made = db.execute(
            'SELECT COALESCE(SUM(amount),0) as s FROM settlement_payments WHERE from_user_id=? AND to_user_id=?',
            (u2['id'], uid)
        ).fetchone()['s']
        net = (they_owe_me + they_said_they_owe + splits_net_to_me) - (i_owe_them + they_said_i_owe + splits_net_i_owe)
        net += payments_i_made - payments_they_made
        result.append({'id': u2['id'], 'name': u2['display_name'], 'net': round(net, 2)})
    return result

# ── Admin Decorator ───────────────────────────────────────────────────────────

def admin_required(f):
    """Blocks route if user is not an admin."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        if not session.get('is_admin'):
            flash('⛔ Admin access only.')
            return redirect(url_for('dashboard'))
        return f(*args, **kwargs)
    return decorated

# ── Auth Routes ───────────────────────────────────────────────────────────────

@app.route('/')
def index():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    return redirect(url_for('dashboard'))

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        username = request.form['username'].strip()
        password = request.form['password']
        db = get_db()
        user = db.execute('SELECT * FROM users WHERE username=?', (username,)).fetchone()
        if user and check_password_hash(user['password_hash'], password):
            # Check if banned
            if user['is_banned']:
                flash('Your account has been banned. Contact the admin.')
                return render_template('login.html')
            session['user_id']      = user['id']
            session['username']     = user['username']
            session['display_name'] = user['display_name']
            session['is_admin']     = bool(user['is_admin'])
            return redirect(url_for('dashboard'))
        flash('Invalid username or password.')
    return render_template('login.html')

@app.route('/register', methods=['GET','POST'])
def register():
    if request.method == 'POST':
        username     = request.form['username'].strip()
        display_name = request.form['display_name'].strip()
        password     = request.form['password']
        budget_limit = float(request.form.get('budget_limit', 0) or 0)
        db = get_db()
        if db.execute('SELECT id FROM users WHERE username=?', (username,)).fetchone():
            flash('Username already taken.')
        else:
            db.execute(
                'INSERT INTO users (username, display_name, password_hash, budget_limit) VALUES (?,?,?,?)',
                (username, display_name, generate_password_hash(password), budget_limit)
            )
            db.commit()
            flash('Account created! Please log in.')
            return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

# ── Dashboard ─────────────────────────────────────────────────────────────────

@app.route('/dashboard')
def dashboard():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db = get_db()
    uid = session['user_id']
    user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if not user:
        session.clear()
        return redirect(url_for('login'))
    now = datetime.now()
    month_start = date(now.year, now.month, 1).isoformat()
    total_all   = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=?', (uid,)).fetchone()['s']
    total_month = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=? AND date>=?', (uid, month_start)).fetchone()['s']
    by_category = db.execute('SELECT category, COALESCE(SUM(amount),0) as total FROM expenses WHERE user_id=? GROUP BY category ORDER BY total DESC', (uid,)).fetchall()
    recent      = db.execute('SELECT * FROM expenses WHERE user_id=? AND is_shared=0 ORDER BY date DESC, created_at DESC LIMIT 8', (uid,)).fetchall()
    savings_goals    = db.execute('SELECT * FROM savings_goals WHERE user_id=?', (uid,)).fetchall()
    budget_additions = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM budget_additions WHERE user_id=?', (uid,)).fetchone()['s']
    total_budget     = (user['budget_limit'] or 0) + budget_additions
    budget_used_pct  = min(100, round((total_month / total_budget) * 100)) if total_budget > 0 else 0
    return render_template('dashboard.html',
        user=user, total_all=total_all, total_month=total_month,
        by_category=by_category, recent=recent, savings_goals=savings_goals,
        budget_used_pct=budget_used_pct, budget_limit=total_budget)

# ── Universal View ────────────────────────────────────────────────────────────

@app.route('/universal')
def universal():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db = get_db()
    users = db.execute('SELECT * FROM users').fetchall()
    now = datetime.now()
    month_start = date(now.year, now.month, 1).isoformat()
    members = []
    for u in users:
        total  = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=?', (u['id'],)).fetchone()['s']
        month  = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=? AND date>=?', (u['id'], month_start)).fetchone()['s']
        budget_add   = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM budget_additions WHERE user_id=?', (u['id'],)).fetchone()['s']
        total_budget = (u['budget_limit'] or 0) + budget_add
        members.append({
            'id': u['id'], 'display_name': u['display_name'], 'username': u['username'],
            'total': total, 'month': month, 'budget': total_budget,
            'pct': min(100, round((month / total_budget * 100))) if total_budget > 0 else 0
        })
    all_recent = db.execute(
        'SELECT e.*, u.display_name FROM expenses e JOIN users u ON e.user_id=u.id ORDER BY e.date DESC, e.created_at DESC LIMIT 20'
    ).fetchall()
    sw_map      = {e['id']: get_shared_with_names(db, e['id']) for e in all_recent}
    shared_exp  = db.execute(
        'SELECT e.*, u.display_name FROM expenses e JOIN users u ON e.user_id=u.id WHERE e.is_shared=1 ORDER BY e.date DESC LIMIT 15'
    ).fetchall()
    sw_shared_map = {e['id']: get_shared_with_names(db, e['id']) for e in shared_exp}
    total_shared  = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE is_shared=1').fetchone()['s']
    return render_template('universal.html',
        members=members, all_recent=all_recent, sw_map=sw_map,
        shared_exp=shared_exp, sw_shared_map=sw_shared_map, total_shared=total_shared)

# ── Personal Expenses ─────────────────────────────────────────────────────────

@app.route('/expenses')
def expenses():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    cat   = request.args.get('category', '')
    month = request.args.get('month', '')
    q      = 'SELECT * FROM expenses WHERE user_id=? AND is_shared=0'
    params = [uid]
    if cat:
        q += ' AND category=?'; params.append(cat)
    if month:
        q += ' AND strftime("%Y-%m", date)=?'; params.append(month)
    q += ' ORDER BY date DESC, created_at DESC'
    all_exp = db.execute(q, params).fetchall()
    return render_template('expenses.html', expenses=all_exp, cat=cat, month=month)

@app.route('/expenses/add', methods=['GET','POST'])
def add_expense():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    if request.method == 'POST':
        title    = request.form['title'].strip()
        amount   = float(request.form['amount'])
        category = request.form['category'].strip()
        exp_date = request.form['date']
        note     = request.form.get('note', '').strip()
        db.execute(
            'INSERT INTO expenses (user_id, title, amount, category, date, note, is_shared) VALUES (?,?,?,?,?,?,0)',
            (uid, title, amount, category, exp_date, note)
        )
        db.commit()
        flash('Expense added.')
        return redirect(url_for('expenses'))
    return render_template('add_expense.html', today=date.today().isoformat())

@app.route('/expenses/edit/<int:eid>', methods=['GET','POST'])
def edit_expense(eid):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    exp = db.execute('SELECT * FROM expenses WHERE id=? AND user_id=? AND is_shared=0', (eid, uid)).fetchone()
    if not exp:
        flash('Not found.')
        return redirect(url_for('expenses'))
    if request.method == 'POST':
        title    = request.form['title'].strip()
        amount   = float(request.form['amount'])
        category = request.form['category'].strip()
        exp_date = request.form['date']
        note     = request.form.get('note', '').strip()
        db.execute(
            'UPDATE expenses SET title=?, amount=?, category=?, date=?, note=?, is_edited=1 WHERE id=? AND user_id=?',
            (title, amount, category, exp_date, note, eid, uid)
        )
        db.commit()
        flash('Expense updated.')
        return redirect(url_for('expenses'))
    return render_template('edit_expense.html', exp=exp, all_users=[], current_shared=[])

@app.route('/expenses/delete/<int:eid>', methods=['POST'])
def delete_expense(eid):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    db.execute('DELETE FROM expenses WHERE id=? AND user_id=? AND is_shared=0', (eid, uid))
    db.commit()
    flash('Expense deleted.')
    return redirect(url_for('expenses'))

# ── Shared Expenses ───────────────────────────────────────────────────────────

@app.route('/shared')
def shared():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    all_users  = db.execute('SELECT * FROM users').fetchall()
    all_shared = db.execute(
        'SELECT e.*, u.display_name as paid_by_name, e.user_id as paid_by_uid FROM expenses e JOIN users u ON e.user_id=u.id WHERE e.is_shared=1 ORDER BY e.date DESC, e.created_at DESC'
    ).fetchall()
    sw_map         = {e['id']: get_shared_with_names(db, e['id']) for e in all_shared}
    all_user_names = {u['id']: u['display_name'] for u in all_users}
    not_included_map = {}
    for e in all_shared:
        sw_ids     = get_shared_with_ids(db, e['id'])
        sw_ids_set = set(sw_ids + [e['paid_by_uid']])
        not_included_map[e['id']] = [all_user_names[uid2] for uid2 in all_user_names if uid2 not in sw_ids_set]
    totals = {u['id']: db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=? AND is_shared=1', (u['id'],)).fetchone()['s'] for u in all_users}
    splits_to_me = db.execute(
        '''SELECT ss.*, u.display_name as owed_by_name, e.title as exp_title, e.date as exp_date, e.amount as total_amount
           FROM shared_splits ss JOIN users u ON ss.owed_by_user_id=u.id JOIN expenses e ON ss.expense_id=e.id
           WHERE ss.paid_by_user_id=? ORDER BY ss.settled ASC, e.date DESC''', (uid,)
    ).fetchall()
    splits_i_owe = db.execute(
        '''SELECT ss.*, u.display_name as paid_by_name, e.title as exp_title, e.date as exp_date, e.amount as total_amount
           FROM shared_splits ss JOIN users u ON ss.paid_by_user_id=u.id JOIN expenses e ON ss.expense_id=e.id
           WHERE ss.owed_by_user_id=? ORDER BY ss.settled ASC, e.date DESC''', (uid,)
    ).fetchall()
    return render_template('shared.html',
        all_shared=all_shared, sw_map=sw_map, not_included_map=not_included_map,
        users=all_users, totals=totals, current_uid=uid,
        splits_to_me=splits_to_me, splits_i_owe=splits_i_owe)

@app.route('/shared/add', methods=['GET','POST'])
def add_shared():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    all_users    = db.execute('SELECT * FROM users WHERE id!=?', (uid,)).fetchall()
    current_user = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    if request.method == 'POST':
        title          = request.form['title'].strip()
        amount         = float(request.form['amount'])
        category       = request.form['category'].strip()
        exp_date       = request.form['date']
        note           = request.form.get('note', '').strip()
        shared_with_ids = [int(x) for x in request.form.getlist('shared_with')]
        if not shared_with_ids:
            flash('Please select at least one person to share with.')
            return render_template('add_shared.html', today=exp_date, all_users=all_users, current_user=current_user)
        cur = db.execute(
            'INSERT INTO expenses (user_id, title, amount, category, date, note, is_shared) VALUES (?,?,?,?,?,?,1)',
            (uid, title, amount, category, exp_date, note)
        )
        exp_id = cur.lastrowid
        for sid in shared_with_ids:
            db.execute('INSERT INTO expense_shared_with (expense_id, user_id) VALUES (?,?)', (exp_id, sid))
        create_splits(db, exp_id, uid, amount, shared_with_ids)
        db.commit()
        flash('Shared expense added and splits created!')
        return redirect(url_for('shared'))
    return render_template('add_shared.html', today=date.today().isoformat(), all_users=all_users, current_user=current_user)

@app.route('/shared/edit/<int:eid>', methods=['GET','POST'])
def edit_shared(eid):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    exp = db.execute('SELECT * FROM expenses WHERE id=? AND user_id=? AND is_shared=1', (eid, uid)).fetchone()
    if not exp:
        flash('Not found or not your expense.')
        return redirect(url_for('shared'))
    all_users      = db.execute('SELECT * FROM users WHERE id!=?', (uid,)).fetchall()
    current_shared = get_shared_with_ids(db, eid)
    if request.method == 'POST':
        title           = request.form['title'].strip()
        amount          = float(request.form['amount'])
        category        = request.form['category'].strip()
        exp_date        = request.form['date']
        note            = request.form.get('note', '').strip()
        shared_with_ids = [int(x) for x in request.form.getlist('shared_with')]
        db.execute(
            'UPDATE expenses SET title=?, amount=?, category=?, date=?, note=?, is_edited=1 WHERE id=? AND user_id=?',
            (title, amount, category, exp_date, note, eid, uid)
        )
        db.execute('DELETE FROM expense_shared_with WHERE expense_id=?', (eid,))
        for sid in shared_with_ids:
            db.execute('INSERT INTO expense_shared_with (expense_id, user_id) VALUES (?,?)', (eid, sid))
        create_splits(db, eid, uid, amount, shared_with_ids)
        db.commit()
        flash('Shared expense updated.')
        return redirect(url_for('shared'))
    return render_template('edit_shared.html', exp=exp, all_users=all_users, current_shared=current_shared)

@app.route('/shared/delete/<int:eid>', methods=['POST'])
def delete_shared(eid):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    db.execute('DELETE FROM expense_shared_with WHERE expense_id=?', (eid,))
    db.execute('DELETE FROM shared_splits WHERE expense_id=?', (eid,))
    db.execute('DELETE FROM expenses WHERE id=? AND user_id=? AND is_shared=1', (eid, uid))
    db.commit()
    flash('Shared expense deleted.')
    return redirect(url_for('shared'))

@app.route('/splits/settle/<int:sid>', methods=['POST'])
def settle_split(sid):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    db.execute('UPDATE shared_splits SET settled=1 WHERE id=? AND (paid_by_user_id=? OR owed_by_user_id=?)', (sid, uid, uid))
    db.commit()
    return redirect(url_for('shared'))

# ── Reports ───────────────────────────────────────────────────────────────────

@app.route('/reports')
def reports():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    monthly = db.execute(
        "SELECT strftime('%Y-%m', date) as month, SUM(amount) as total, COUNT(*) as count FROM expenses WHERE user_id=? GROUP BY month ORDER BY month DESC LIMIT 12",
        (uid,)
    ).fetchall()
    by_cat = db.execute(
        'SELECT category, SUM(amount) as total, COUNT(*) as count FROM expenses WHERE user_id=? GROUP BY category ORDER BY total DESC', (uid,)
    ).fetchall()
    avg_monthly = db.execute(
        "SELECT AVG(monthly_total) as avg FROM (SELECT SUM(amount) as monthly_total FROM expenses WHERE user_id=? GROUP BY strftime('%Y-%m', date))", (uid,)
    ).fetchone()['avg'] or 0
    debts       = db.execute('SELECT * FROM debts WHERE user_id=? ORDER BY created_at DESC', (uid,)).fetchall()
    total_all   = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=?', (uid,)).fetchone()['s']
    total_count = db.execute('SELECT COUNT(*) as c FROM expenses WHERE user_id=?', (uid,)).fetchone()['c']
    splits_owed_to_me = db.execute(
        '''SELECT ss.*, u.display_name as owed_by_name, e.title as exp_title, e.date as exp_date, e.amount as total_amount
           FROM shared_splits ss JOIN users u ON ss.owed_by_user_id=u.id JOIN expenses e ON ss.expense_id=e.id
           WHERE ss.paid_by_user_id=? ORDER BY e.date DESC''', (uid,)
    ).fetchall()
    splits_i_owe = db.execute(
        '''SELECT ss.*, u.display_name as paid_by_name, e.title as exp_title, e.date as exp_date, e.amount as total_amount
           FROM shared_splits ss JOIN users u ON ss.paid_by_user_id=u.id JOIN expenses e ON ss.expense_id=e.id
           WHERE ss.owed_by_user_id=? ORDER BY e.date DESC''', (uid,)
    ).fetchall()
    return render_template('reports.html',
        monthly=monthly, by_cat=by_cat, avg_monthly=round(avg_monthly, 2),
        debts=debts, total_all=total_all, total_count=total_count,
        splits_owed_to_me=splits_owed_to_me, splits_i_owe=splits_i_owe)

# ── Budget ────────────────────────────────────────────────────────────────────

@app.route('/budget/add', methods=['POST'])
def add_budget():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    amount = float(request.form.get('amount', 0) or 0)
    note   = request.form.get('note', '').strip()
    if amount > 0:
        db.execute('INSERT INTO budget_additions (user_id, amount, note) VALUES (?,?,?)', (uid, amount, note))
        db.commit()
        flash(f'Rs. {int(amount)} added to your budget.')
    return redirect(url_for('profile'))

# ── Reset ─────────────────────────────────────────────────────────────────────

@app.route('/reset', methods=['POST'])
def reset_data():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    if request.form.get('reset_password', '') != RESET_PASSWORD:
        flash('Wrong reset password. No data deleted.')
        return redirect(url_for('dashboard'))
    db = get_db()
    for tbl in ['shared_splits','expense_shared_with','expenses','savings_goals','debts','budget_additions']:
        db.execute(f'DELETE FROM {tbl}')
    db.commit()
    flash('All data reset. User accounts kept.')
    return redirect(url_for('dashboard'))

# ── Goals ─────────────────────────────────────────────────────────────────────

@app.route('/goals', methods=['GET','POST'])
def goals():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    if request.method == 'POST':
        db.execute(
            'INSERT INTO savings_goals (user_id, title, target_amount, saved_amount, deadline) VALUES (?,?,?,?,?)',
            (uid, request.form['title'].strip(), float(request.form['target']),
             float(request.form.get('saved', 0) or 0), request.form.get('deadline') or None)
        )
        db.commit()
        flash('Goal added.')
    all_goals = db.execute('SELECT * FROM savings_goals WHERE user_id=? ORDER BY created_at DESC', (uid,)).fetchall()
    return render_template('goals.html', goals=all_goals)

@app.route('/goals/update/<int:gid>', methods=['POST'])
def update_goal(gid):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db = get_db()
    db.execute('UPDATE savings_goals SET saved_amount=? WHERE id=? AND user_id=?',
               (float(request.form['saved']), gid, session['user_id']))
    db.commit()
    return redirect(url_for('goals'))

@app.route('/goals/delete/<int:gid>', methods=['POST'])
def delete_goal(gid):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db = get_db()
    db.execute('DELETE FROM savings_goals WHERE id=? AND user_id=?', (gid, session['user_id']))
    db.commit()
    return redirect(url_for('goals'))

# ── Debts ─────────────────────────────────────────────────────────────────────

@app.route('/debts', methods=['GET','POST'])
def debts():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    if request.method == 'POST':
        db.execute(
            'INSERT INTO debts (user_id, person_name, amount, direction, note) VALUES (?,?,?,?,?)',
            (uid, request.form['person'].strip(), float(request.form['amount']),
             request.form['direction'], request.form.get('note', '').strip())
        )
        db.commit()
        flash('Debt recorded.')
    all_debts    = db.execute('SELECT * FROM debts WHERE user_id=? ORDER BY created_at DESC', (uid,)).fetchall()
    user         = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    my_name      = user['display_name'].lower()
    my_username  = user['username'].lower()
    others_debts = db.execute(
        '''SELECT d.*, u.display_name as from_user FROM debts d
           JOIN users u ON d.user_id=u.id
           WHERE d.user_id!=? AND d.settled=0
           AND (LOWER(d.person_name)=? OR LOWER(d.person_name)=?)''',
        (uid, my_name, my_username)
    ).fetchall()
    splits_to_me = db.execute(
        '''SELECT ss.*, u.display_name as owed_by_name, e.title as exp_title, e.date as exp_date, e.amount as total_amount
           FROM shared_splits ss JOIN users u ON ss.owed_by_user_id=u.id JOIN expenses e ON ss.expense_id=e.id
           WHERE ss.paid_by_user_id=? ORDER BY ss.settled ASC, e.date DESC''', (uid,)
    ).fetchall()
    splits_i_owe = db.execute(
        '''SELECT ss.*, u.display_name as paid_by_name, e.title as exp_title, e.date as exp_date, e.amount as total_amount
           FROM shared_splits ss JOIN users u ON ss.paid_by_user_id=u.id JOIN expenses e ON ss.expense_id=e.id
           WHERE ss.owed_by_user_id=? ORDER BY ss.settled ASC, e.date DESC''', (uid,)
    ).fetchall()
    budget_additions = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM budget_additions WHERE user_id=?', (uid,)).fetchone()['s']
    total_budget     = (user['budget_limit'] or 0) + budget_additions
    total_spent      = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=?', (uid,)).fetchone()['s']
    remaining        = total_budget - total_spent
    net_settlements = build_net_settlements(db, uid)
    return render_template('debts.html',
        debts=all_debts, others_debts=others_debts,
        splits_to_me=splits_to_me, splits_i_owe=splits_i_owe,
        remaining=remaining, total_budget=total_budget, total_spent=total_spent,
        net_settlements=net_settlements)

@app.route('/debts/settle/<int:did>', methods=['POST'])
def settle_debt(did):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db = get_db()
    db.execute('UPDATE debts SET settled=1 WHERE id=? AND user_id=?', (did, session['user_id']))
    db.commit()
    return redirect(url_for('debts'))

@app.route('/debts/delete/<int:did>', methods=['POST'])
def delete_debt(did):
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db = get_db()
    db.execute('DELETE FROM debts WHERE id=? AND user_id=?', (did, session['user_id']))
    db.commit()
    flash('Debt deleted.')
    return redirect(url_for('debts'))

# ── Pay Debts ─────────────────────────────────────────────────────────────────

@app.route('/pay-debts', methods=['GET', 'POST'])
def pay_debts():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    net_settlements = build_net_settlements(db, uid)
    people_i_owe    = [ns for ns in net_settlements if ns['net'] < 0]
    if request.method == 'POST':
        to_user_id = int(request.form['to_user_id'])
        amount     = float(request.form['amount'])
        note       = request.form.get('note', '').strip()
        target     = next((ns for ns in net_settlements if ns['id'] == to_user_id), None)
        if not target or target['net'] >= 0:
            flash('You do not owe this person.')
            return redirect(url_for('pay_debts'))
        if amount <= 0:
            flash('Amount must be greater than 0.')
            return redirect(url_for('pay_debts'))
        if amount > abs(target['net']):
            flash(f"Cannot pay more than you owe: Rs. {abs(target['net']):.0f}")
            return redirect(url_for('pay_debts'))
        db.execute(
            'INSERT INTO settlement_payments (from_user_id, to_user_id, amount, note) VALUES (?,?,?,?)',
            (uid, to_user_id, amount, note)
        )
        db.commit()
        flash(f"Payment of Rs. {amount:.0f} to {target['name']} recorded. Balance updated.")
        return redirect(url_for('pay_debts'))
    recent_payments = db.execute(
        '''SELECT sp.*, u.display_name as to_name
           FROM settlement_payments sp
           JOIN users u ON sp.to_user_id=u.id
           WHERE sp.from_user_id=?
           ORDER BY sp.created_at DESC LIMIT 10''',
        (uid,)
    ).fetchall()
    return render_template('pay_debts.html',
        net_settlements=net_settlements,
        people_i_owe=people_i_owe,
        recent_payments=recent_payments)

# ── Profile ───────────────────────────────────────────────────────────────────

@app.route('/profile', methods=['GET','POST'])
def profile():
    if 'user_id' not in session:
        return redirect(url_for('login'))
    db  = get_db()
    uid = session['user_id']
    if request.method == 'POST':
        display_name = request.form['display_name'].strip()
        budget_limit = float(request.form.get('budget_limit', 0) or 0)
        new_pass     = request.form.get('new_password', '').strip()
        if new_pass:
            db.execute('UPDATE users SET display_name=?, budget_limit=?, password_hash=? WHERE id=?',
                (display_name, budget_limit, generate_password_hash(new_pass), uid))
        else:
            db.execute('UPDATE users SET display_name=?, budget_limit=? WHERE id=?',
                (display_name, budget_limit, uid))
        db.commit()
        session['display_name'] = display_name
        flash('Profile updated.')
    user             = db.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
    budget_additions = db.execute('SELECT * FROM budget_additions WHERE user_id=? ORDER BY created_at DESC', (uid,)).fetchall()
    total_added      = sum(r['amount'] for r in budget_additions)
    return render_template('profile.html', user=user, budget_additions=budget_additions, total_added=total_added)

# ── API ───────────────────────────────────────────────────────────────────────

@app.route('/api/monthly-data')
def api_monthly():
    if 'user_id' not in session:
        return jsonify([])
    db   = get_db()
    data = db.execute(
        "SELECT strftime('%Y-%m', date) as month, SUM(amount) as total FROM expenses WHERE user_id=? GROUP BY month ORDER BY month ASC LIMIT 12",
        (session['user_id'],)
    ).fetchall()
    return jsonify([dict(r) for r in data])

# ═══════════════════════════════════════════════════════════════
#  ADMIN PANEL
# ═══════════════════════════════════════════════════════════════

@app.route('/admin')
@admin_required
def admin_dashboard():
    db = get_db()
    total_users      = db.execute('SELECT COUNT(*) as c FROM users').fetchone()['c']
    banned_users     = db.execute('SELECT COUNT(*) as c FROM users WHERE is_banned=1').fetchone()['c']
    total_expenses   = db.execute('SELECT COUNT(*) as c FROM expenses').fetchone()['c']
    total_money      = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses').fetchone()['s']
    total_shared     = db.execute('SELECT COUNT(*) as c FROM expenses WHERE is_shared=1').fetchone()['c']
    total_goals      = db.execute('SELECT COUNT(*) as c FROM savings_goals').fetchone()['c']
    total_debts      = db.execute('SELECT COUNT(*) as c FROM debts WHERE settled=0').fetchone()['c']
    unsettled_splits = db.execute('SELECT COUNT(*) as c FROM shared_splits WHERE settled=0').fetchone()['c']
    users      = db.execute('SELECT * FROM users ORDER BY created_at DESC').fetchall()
    user_stats = []
    for u in users:
        exp_total = db.execute('SELECT COALESCE(SUM(amount),0) as s FROM expenses WHERE user_id=?', (u['id'],)).fetchone()['s']
        exp_count = db.execute('SELECT COUNT(*) as c FROM expenses WHERE user_id=?', (u['id'],)).fetchone()['c']
        user_stats.append({
            'id': u['id'], 'username': u['username'],
            'display_name': u['display_name'],
            'is_admin': u['is_admin'], 'is_banned': u['is_banned'],
            'budget_limit': u['budget_limit'] or 0,
            'created_at': u['created_at'],
            'exp_total': exp_total, 'exp_count': exp_count
        })
    recent_expenses = db.execute(
        '''SELECT e.*, u.display_name, u.username
           FROM expenses e JOIN users u ON e.user_id=u.id
           ORDER BY e.created_at DESC LIMIT 15'''
    ).fetchall()
    return render_template('admin.html',
        total_users=total_users, banned_users=banned_users,
        total_expenses=total_expenses, total_money=total_money,
        total_shared=total_shared, total_goals=total_goals,
        total_debts=total_debts, unsettled_splits=unsettled_splits,
        user_stats=user_stats, recent_expenses=recent_expenses)

@app.route('/admin/ban/<int:uid>', methods=['POST'])
@admin_required
def admin_ban_user(uid):
    if uid == session['user_id']:
        flash('You cannot ban yourself.')
        return redirect(url_for('admin_dashboard'))
    db = get_db()
    db.execute('UPDATE users SET is_banned=1 WHERE id=?', (uid,))
    db.commit()
    flash('User banned.')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/unban/<int:uid>', methods=['POST'])
@admin_required
def admin_unban_user(uid):
    db = get_db()
    db.execute('UPDATE users SET is_banned=0 WHERE id=?', (uid,))
    db.commit()
    flash('User unbanned.')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/make_admin/<int:uid>', methods=['POST'])
@admin_required
def admin_make_admin(uid):
    db = get_db()
    db.execute('UPDATE users SET is_admin=1 WHERE id=?', (uid,))
    db.commit()
    flash('User promoted to admin.')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/remove_admin/<int:uid>', methods=['POST'])
@admin_required
def admin_remove_admin(uid):
    if uid == session['user_id']:
        flash('You cannot remove your own admin rights.')
        return redirect(url_for('admin_dashboard'))
    db = get_db()
    db.execute('UPDATE users SET is_admin=0 WHERE id=?', (uid,))
    db.commit()
    flash('Admin rights removed.')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/delete_user/<int:uid>', methods=['POST'])
@admin_required
def admin_delete_user(uid):
    if uid == session['user_id']:
        flash('You cannot delete your own account from here.')
        return redirect(url_for('admin_dashboard'))
    db = get_db()
    exp_ids = [r['id'] for r in db.execute('SELECT id FROM expenses WHERE user_id=?', (uid,)).fetchall()]
    for eid in exp_ids:
        db.execute('DELETE FROM expense_shared_with WHERE expense_id=?', (eid,))
        db.execute('DELETE FROM shared_splits WHERE expense_id=?', (eid,))
    db.execute('DELETE FROM expenses WHERE user_id=?', (uid,))
    db.execute('DELETE FROM savings_goals WHERE user_id=?', (uid,))
    db.execute('DELETE FROM debts WHERE user_id=?', (uid,))
    db.execute('DELETE FROM budget_additions WHERE user_id=?', (uid,))
    db.execute('DELETE FROM shared_splits WHERE paid_by_user_id=? OR owed_by_user_id=?', (uid, uid))
    db.execute('DELETE FROM users WHERE id=?', (uid,))
    db.commit()
    flash('User and all their data deleted.')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/delete_expense/<int:eid>', methods=['POST'])
@admin_required
def admin_delete_expense(eid):
    db = get_db()
    db.execute('DELETE FROM expense_shared_with WHERE expense_id=?', (eid,))
    db.execute('DELETE FROM shared_splits WHERE expense_id=?', (eid,))
    db.execute('DELETE FROM expenses WHERE id=?', (eid,))
    db.commit()
    flash('Expense deleted.')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/reset_user/<int:uid>', methods=['POST'])
@admin_required
def admin_reset_user(uid):
    db = get_db()
    exp_ids = [r['id'] for r in db.execute('SELECT id FROM expenses WHERE user_id=?', (uid,)).fetchall()]
    for eid in exp_ids:
        db.execute('DELETE FROM expense_shared_with WHERE expense_id=?', (eid,))
        db.execute('DELETE FROM shared_splits WHERE expense_id=?', (eid,))
    db.execute('DELETE FROM expenses WHERE user_id=?', (uid,))
    db.execute('DELETE FROM savings_goals WHERE user_id=?', (uid,))
    db.execute('DELETE FROM debts WHERE user_id=?', (uid,))
    db.execute('DELETE FROM budget_additions WHERE user_id=?', (uid,))
    db.commit()
    flash('User data reset (account kept).')
    return redirect(url_for('admin_dashboard'))

@app.route('/admin/expenses')
@admin_required
def admin_all_expenses():
    db         = get_db()
    uid_filter = request.args.get('user_id', '')
    q          = '''SELECT e.*, u.display_name, u.username
                    FROM expenses e JOIN users u ON e.user_id=u.id'''
    params = []
    if uid_filter:
        q += ' WHERE e.user_id=?'
        params.append(uid_filter)
    q += ' ORDER BY e.created_at DESC'
    expenses = db.execute(q, params).fetchall()
    users    = db.execute('SELECT id, display_name, username FROM users ORDER BY display_name').fetchall()
    return render_template('admin_expenses.html', expenses=expenses, users=users, uid_filter=uid_filter)

# ── Run ───────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5002)