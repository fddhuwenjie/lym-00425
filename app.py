import sqlite3
import json
import difflib
import os
import hashlib
from datetime import datetime
from flask import Flask, request, jsonify, g, send_from_directory, Response

app = Flask(__name__, static_folder='static', static_url_path='')
DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs.db')

ROLES = ['owner', 'editor', 'commenter', 'viewer']
ROLE_HIERARCHY = {'owner': 4, 'editor': 3, 'commenter': 2, 'viewer': 1}


def get_db():
    if 'db' not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop('db', None)
    if db is not None:
        db.close()


def init_db():
    conn = sqlite3.connect(DATABASE)
    c = conn.cursor()
    c.executescript('''
    CREATE TABLE IF NOT EXISTS documents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        content TEXT NOT NULL DEFAULT '',
        tags TEXT DEFAULT '[]',
        last_editor TEXT NOT NULL DEFAULT 'anonymous',
        updated_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        checksum TEXT DEFAULT '',
        owner TEXT NOT NULL DEFAULT 'anonymous'
    );

    CREATE TABLE IF NOT EXISTS versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        tags TEXT DEFAULT '[]',
        editor TEXT NOT NULL,
        created_at TEXT NOT NULL,
        checksum TEXT DEFAULT '',
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        version INTEGER,
        author TEXT NOT NULL,
        content TEXT NOT NULL,
        anchor_text TEXT DEFAULT '',
        start_pos INTEGER DEFAULT 0,
        end_pos INTEGER DEFAULT 0,
        created_at TEXT NOT NULL,
        resolved INTEGER DEFAULT 0,
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS rollback_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        from_version INTEGER NOT NULL,
        to_version INTEGER NOT NULL,
        operator TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS members (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        username TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'viewer',
        added_by TEXT NOT NULL DEFAULT 'anonymous',
        added_at TEXT NOT NULL,
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
        UNIQUE(document_id, username)
    );

    CREATE TABLE IF NOT EXISTS publish_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        requester TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        release_notes TEXT DEFAULT '',
        reviewer TEXT DEFAULT '',
        review_comment TEXT DEFAULT '',
        reviewed_at TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS published_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        version INTEGER NOT NULL,
        title TEXT NOT NULL,
        content TEXT NOT NULL,
        tags TEXT DEFAULT '[]',
        publisher TEXT NOT NULL,
        release_notes TEXT DEFAULT '',
        published_at TEXT NOT NULL,
        checksum TEXT DEFAULT '',
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS edit_conflicts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        user_content TEXT NOT NULL DEFAULT '',
        server_content TEXT NOT NULL DEFAULT '',
        conflict_data TEXT DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'unresolved',
        resolved_by TEXT DEFAULT '',
        created_at TEXT NOT NULL,
        resolved_at TEXT DEFAULT '',
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS export_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        document_id INTEGER NOT NULL,
        exporter TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'viewer',
        exported_at TEXT NOT NULL,
        FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    );
    ''')

    c.execute("PRAGMA table_info(documents)")
    columns = [col[1] for col in c.fetchall()]
    if 'owner' not in columns:
        c.execute("ALTER TABLE documents ADD COLUMN owner TEXT NOT NULL DEFAULT 'anonymous'")

    conn.commit()
    conn.close()


def compute_checksum(content):
    return hashlib.md5(content.encode('utf-8')).hexdigest()


def row_to_dict(row):
    if row is None:
        return None
    d = dict(row)
    for key in ['tags']:
        if key in d and d[key]:
            try:
                d[key] = json.loads(d[key])
            except (json.JSONDecodeError, TypeError):
                d[key] = []
    if 'conflict_data' in d and d['conflict_data']:
        try:
            d['conflict_data'] = json.loads(d['conflict_data'])
        except (json.JSONDecodeError, TypeError):
            d['conflict_data'] = []
    return d


def now_iso():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def compute_diff(old_content, new_content):
    differ = difflib.SequenceMatcher(None, old_content, new_content)
    changes = []
    for tag, i1, i2, j1, j2 in differ.get_opcodes():
        if tag != 'equal':
            changes.append({
                'type': tag,
                'old_start': i1,
                'old_end': i2,
                'new_start': j1,
                'new_end': j2,
                'old_text': old_content[i1:i2],
                'new_text': new_content[j1:j2]
            })
    return changes


def build_merged_with_conflicts(old_content, user_content, server_content):
    lines_old = old_content.splitlines(keepends=True)
    lines_user = user_content.splitlines(keepends=True)
    lines_server = server_content.splitlines(keepends=True)

    merged = []
    matcher = difflib.SequenceMatcher(None, lines_user, lines_server)
    conflict_blocks = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            merged.extend(lines_user[i1:i2])
        elif tag == 'replace':
            conflict_start = len(merged)
            merged.append('<<<<<<< YOURS\n')
            merged.extend(lines_user[i1:i2])
            merged.append('=======\n')
            merged.extend(lines_server[j1:j2])
            merged.append('>>>>>>> SERVER\n')
            conflict_blocks.append({
                'line_start': conflict_start + 1,
                'line_end': len(merged),
                'user_text': ''.join(lines_user[i1:i2]),
                'server_text': ''.join(lines_server[j1:j2])
            })
        elif tag == 'delete':
            conflict_start = len(merged)
            merged.append('<<<<<<< YOURS (deleted)\n')
            merged.append('=======\n')
            merged.extend(lines_server[j1:j2])
            merged.append('>>>>>>> SERVER\n')
            conflict_blocks.append({
                'line_start': conflict_start + 1,
                'line_end': len(merged),
                'user_text': ''.join(lines_user[i1:i2]),
                'server_text': ''.join(lines_server[j1:j2])
            })
        elif tag == 'insert':
            conflict_start = len(merged)
            merged.append('<<<<<<< YOURS\n')
            merged.extend(lines_user[i1:i2])
            merged.append('=======\n')
            merged.append('>>>>>>> SERVER (deleted)\n')
            conflict_blocks.append({
                'line_start': conflict_start + 1,
                'line_end': len(merged),
                'user_text': ''.join(lines_user[i1:i2]),
                'server_text': ''.join(lines_server[j1:j2])
            })

    return ''.join(merged), conflict_blocks


def get_member_role(db, doc_id, username):
    if not username:
        return None
    doc = db.execute("SELECT owner FROM documents WHERE id=?", (doc_id,)).fetchone()
    if doc and doc['owner'] == username:
        return 'owner'
    member = db.execute(
        "SELECT role FROM members WHERE document_id=? AND username=?",
        (doc_id, username)
    ).fetchone()
    if member:
        return member['role']
    return None


def get_user_role(db, doc_id, username):
    role = get_member_role(db, doc_id, username)
    return role


def require_role(doc_id, username, min_role):
    db = get_db()
    role = get_user_role(db, doc_id, username)
    if role is None:
        return False, jsonify({'error': 'Access denied: not a member of this document'}), 403
    if ROLE_HIERARCHY.get(role, 0) < ROLE_HIERARCHY.get(min_role, 0):
        return False, jsonify({'error': f'Permission denied: requires {min_role} role, you have {role}'}), 403
    return True, None, None


def require_role_or_owner(doc_id, username, min_role):
    db = get_db()
    role = get_user_role(db, doc_id, username)
    if role is None:
        return False, jsonify({'error': 'Access denied: not a member of this document'}), 403
    if role == 'owner':
        return True, None, None
    if ROLE_HIERARCHY.get(role, 0) < ROLE_HIERARCHY.get(min_role, 0):
        return False, jsonify({'error': f'Permission denied: requires {min_role} role, you have {role}'}), 403
    return True, None, None


@app.route('/')
def index():
    return send_from_directory('static', 'index.html')


@app.route('/api/documents', methods=['GET'])
def list_documents():
    username = request.args.get('username', '').strip()
    tag = request.args.get('tag', '').strip()
    db = get_db()
    if username:
        rows = db.execute(
            """SELECT d.* FROM documents d
               LEFT JOIN members m ON d.id = m.document_id AND m.username = ?
               WHERE d.owner = ? OR m.username = ?
               ORDER BY d.updated_at DESC""",
            (username, username, username)
        ).fetchall()
    elif tag:
        rows = db.execute(
            "SELECT * FROM documents WHERE tags LIKE ? ORDER BY updated_at DESC",
            (f'%{tag}%',)
        ).fetchall()
    else:
        rows = db.execute("SELECT * FROM documents ORDER BY updated_at DESC").fetchall()
    docs = []
    for r in rows:
        d = row_to_dict(r)
        if tag:
            if tag not in d.get('tags', []):
                continue
        d['my_role'] = get_user_role(db, d['id'], username) if username else None
        docs.append(d)
    return jsonify(docs)


@app.route('/api/documents', methods=['POST'])
def create_document():
    data = request.get_json() or {}
    title = data.get('title', 'Untitled Document').strip() or 'Untitled Document'
    content = data.get('content', '')
    tags = data.get('tags', [])
    editor = data.get('editor', 'anonymous').strip() or 'anonymous'
    now = now_iso()
    checksum = compute_checksum(content)
    db = get_db()
    cur = db.execute(
        "INSERT INTO documents (title, content, tags, last_editor, updated_at, created_at, version, checksum, owner) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)",
        (title, content, json.dumps(tags, ensure_ascii=False), editor, now, now, checksum, editor)
    )
    doc_id = cur.lastrowid
    db.execute(
        "INSERT INTO versions (document_id, version, title, content, tags, editor, created_at, checksum) VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
        (doc_id, title, content, json.dumps(tags, ensure_ascii=False), editor, now, checksum)
    )
    db.commit()
    row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    result = row_to_dict(row)
    result['my_role'] = 'owner'
    return jsonify(result), 201


@app.route('/api/documents/<int:doc_id>', methods=['GET'])
def get_document(doc_id):
    username = request.args.get('username', '').strip()
    db = get_db()
    row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Document not found'}), 404

    role = get_user_role(db, doc_id, username)
    if role is None:
        return jsonify({'error': 'Access denied: not a member of this document'}), 403

    doc = row_to_dict(row)

    if role == 'viewer':
        latest_pub = db.execute(
            "SELECT * FROM published_versions WHERE document_id=? ORDER BY published_at DESC LIMIT 1",
            (doc_id,)
        ).fetchone()
        if latest_pub:
            doc['content'] = latest_pub['content']
            doc['title'] = latest_pub['title']
            doc['viewing_published_version'] = latest_pub['version']
        else:
            doc['content'] = ''
            doc['viewing_published_version'] = None

    doc['my_role'] = role
    return jsonify(doc)


@app.route('/api/documents/<int:doc_id>', methods=['PUT'])
def update_document(doc_id):
    data = request.get_json() or {}
    editor = data.get('editor', 'anonymous').strip() or 'anonymous'

    ok, err_resp, err_code = require_role_or_owner(doc_id, editor, 'editor')
    if not ok:
        return err_resp, err_code

    db = get_db()
    row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Document not found'}), 404

    doc = dict(row)
    base_version = int(data.get('base_version', doc['version']))
    client_checksum = data.get('base_checksum', '')

    new_title = data.get('title', doc['title'])
    new_content = data.get('content', doc['content'])
    new_tags = data.get('tags', json.loads(doc['tags']) if doc['tags'] else [])
    server_content = doc['content']
    server_version = doc['version']
    server_checksum = doc['checksum']

    conflict_mode = data.get('conflict_mode', 'detect')

    if base_version != server_version or (client_checksum and client_checksum != server_checksum):
        if conflict_mode == 'force':
            pass
        elif conflict_mode == 'accept_server':
            return jsonify({
                'status': 'no_change',
                'document': row_to_dict(row),
                'message': 'Accepted server version, no changes applied'
            }), 200
        else:
            merged_content, conflicts = build_merged_with_conflicts(
                data.get('base_content', ''), new_content, server_content
            )
            diffs = compute_diff(server_content, new_content)
            now = now_iso()
            db.execute(
                "INSERT INTO edit_conflicts (document_id, user_content, server_content, conflict_data, status, created_at) VALUES (?, ?, ?, ?, 'unresolved', ?)",
                (doc_id, new_content, server_content, json.dumps(conflicts, ensure_ascii=False), now)
            )
            db.commit()
            return jsonify({
                'status': 'conflict',
                'message': 'Edit conflict detected',
                'server_version': server_version,
                'your_base_version': base_version,
                'conflicts': conflicts,
                'merged_content': merged_content,
                'server_content': server_content,
                'your_content': new_content,
                'diffs': diffs
            }), 409

    new_version = server_version + 1
    now = now_iso()
    new_checksum = compute_checksum(new_content)

    db.execute(
        "UPDATE documents SET title=?, content=?, tags=?, last_editor=?, updated_at=?, version=?, checksum=? WHERE id=?",
        (new_title, new_content, json.dumps(new_tags, ensure_ascii=False), editor, now, new_version, new_checksum, doc_id)
    )
    db.execute(
        "INSERT INTO versions (document_id, version, title, content, tags, editor, created_at, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (doc_id, new_version, new_title, new_content, json.dumps(new_tags, ensure_ascii=False), editor, now, new_checksum)
    )
    db.commit()
    updated = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    result = row_to_dict(updated)
    result['my_role'] = get_user_role(db, doc_id, editor)
    return jsonify({'status': 'ok', 'document': result})


@app.route('/api/documents/<int:doc_id>', methods=['DELETE'])
def delete_document(doc_id):
    data = request.get_json() or {}
    username = data.get('username', request.args.get('username', '')).strip()
    db = get_db()
    doc = db.execute("SELECT owner FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not doc:
        return jsonify({'error': 'Document not found'}), 404
    if doc['owner'] != username:
        return jsonify({'error': 'Only the owner can delete this document'}), 403
    db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
    db.commit()
    return jsonify({'status': 'ok'})


@app.route('/api/documents/<int:doc_id>/versions', methods=['GET'])
def list_versions(doc_id):
    username = request.args.get('username', '').strip()
    ok, err_resp, err_code = require_role_or_owner(doc_id, username, 'editor')
    if not ok:
        return err_resp, err_code
    db = get_db()
    rows = db.execute(
        "SELECT * FROM versions WHERE document_id=? ORDER BY version DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.route('/api/documents/<int:doc_id>/versions/<int:version>', methods=['GET'])
def get_version(doc_id, version):
    username = request.args.get('username', '').strip()
    ok, err_resp, err_code = require_role_or_owner(doc_id, username, 'editor')
    if not ok:
        return err_resp, err_code
    db = get_db()
    row = db.execute(
        "SELECT * FROM versions WHERE document_id=? AND version=?",
        (doc_id, version)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Version not found'}), 404
    return jsonify(row_to_dict(row))


@app.route('/api/documents/<int:doc_id>/rollback', methods=['POST'])
def rollback(doc_id):
    data = request.get_json() or {}
    operator = data.get('operator', 'anonymous').strip() or 'anonymous'
    ok, err_resp, err_code = require_role_or_owner(doc_id, operator, 'editor')
    if not ok:
        return err_resp, err_code
    target_version = int(data.get('version'))
    db = get_db()
    doc_row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not doc_row:
        return jsonify({'error': 'Document not found'}), 404
    ver_row = db.execute(
        "SELECT * FROM versions WHERE document_id=? AND version=?",
        (doc_id, target_version)
    ).fetchone()
    if not ver_row:
        return jsonify({'error': 'Target version not found'}), 404

    doc = dict(doc_row)
    ver = dict(ver_row)
    new_version = doc['version'] + 1
    now = now_iso()
    new_checksum = compute_checksum(ver['content'])

    db.execute(
        "UPDATE documents SET title=?, content=?, tags=?, last_editor=?, updated_at=?, version=?, checksum=? WHERE id=?",
        (ver['title'], ver['content'], ver['tags'], operator, now, new_version, new_checksum, doc_id)
    )
    db.execute(
        "INSERT INTO versions (document_id, version, title, content, tags, editor, created_at, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (doc_id, new_version, ver['title'], ver['content'], ver['tags'], f'{operator} (rollback to v{target_version})', now, new_checksum)
    )
    db.execute(
        "INSERT INTO rollback_logs (document_id, from_version, to_version, operator, created_at) VALUES (?, ?, ?, ?, ?)",
        (doc_id, doc['version'], target_version, operator, now)
    )
    db.commit()
    updated = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    return jsonify({'status': 'ok', 'document': row_to_dict(updated), 'rolled_back_to': target_version})


@app.route('/api/documents/<int:doc_id>/rollback-logs', methods=['GET'])
def list_rollback_logs(doc_id):
    username = request.args.get('username', '').strip()
    ok, err_resp, err_code = require_role_or_owner(doc_id, username, 'editor')
    if not ok:
        return err_resp, err_code
    db = get_db()
    rows = db.execute(
        "SELECT * FROM rollback_logs WHERE document_id=? ORDER BY created_at DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/documents/<int:doc_id>/comments', methods=['GET'])
def list_comments(doc_id):
    username = request.args.get('username', '').strip()
    db = get_db()
    role = get_user_role(db, doc_id, username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403
    version = request.args.get('version')
    if version:
        rows = db.execute(
            "SELECT * FROM comments WHERE document_id=? AND version=? ORDER BY created_at DESC",
            (doc_id, int(version))
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM comments WHERE document_id=? ORDER BY created_at DESC",
            (doc_id,)
        ).fetchall()

    result = []
    for r in rows:
        c = dict(r)
        if role == 'commenter' and c['author'] != username:
            c['content'] = '(评论内容仅作者可见)'
        result.append(c)
    return jsonify(result)


@app.route('/api/documents/<int:doc_id>/comments', methods=['POST'])
def create_comment(doc_id):
    data = request.get_json() or {}
    author = data.get('author', 'anonymous').strip() or 'anonymous'
    ok, err_resp, err_code = require_role_or_owner(doc_id, author, 'commenter')
    if not ok:
        return err_resp, err_code
    content = data.get('content', '').strip()
    if not content:
        return jsonify({'error': 'Comment content is required'}), 400
    version = data.get('version')
    anchor_text = data.get('anchor_text', '')
    start_pos = int(data.get('start_pos', 0))
    end_pos = int(data.get('end_pos', 0))
    now = now_iso()
    db = get_db()
    cur = db.execute(
        "INSERT INTO comments (document_id, version, author, content, anchor_text, start_pos, end_pos, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (doc_id, version, author, content, anchor_text, start_pos, end_pos, now)
    )
    db.commit()
    row = db.execute("SELECT * FROM comments WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route('/api/comments/<int:comment_id>', methods=['PUT'])
def update_comment(comment_id):
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    db = get_db()
    row = db.execute("SELECT * FROM comments WHERE id=?", (comment_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Comment not found'}), 404

    comment = dict(row)
    role = get_user_role(db, comment['document_id'], username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403

    if role == 'commenter' and comment['author'] != username:
        return jsonify({'error': 'Commenters can only modify their own comments'}), 403

    resolved = data.get('resolved', row['resolved'])
    content = data.get('content', row['content'])

    if role == 'commenter' and comment['author'] == username:
        if data.get('resolved') is not None and int(resolved) != row['resolved']:
            pass
        content = data.get('content', row['content'])

    db.execute(
        "UPDATE comments SET content=?, resolved=? WHERE id=?",
        (content, 1 if resolved else 0, comment_id)
    )
    db.commit()
    updated = db.execute("SELECT * FROM comments WHERE id=?", (comment_id,)).fetchone()
    return jsonify(dict(updated))


@app.route('/api/comments/<int:comment_id>', methods=['DELETE'])
def delete_comment(comment_id):
    data = request.get_json() or {}
    username = data.get('username', '').strip() or request.args.get('username', '').strip()
    db = get_db()
    row = db.execute("SELECT * FROM comments WHERE id=?", (comment_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Comment not found'}), 404

    comment = dict(row)
    role = get_user_role(db, comment['document_id'], username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403

    if role == 'commenter' and comment['author'] != username:
        return jsonify({'error': 'Commenters can only delete their own comments'}), 403

    db.execute("DELETE FROM comments WHERE id=?", (comment_id,))
    db.commit()
    return jsonify({'status': 'ok'})


@app.route('/api/documents/<int:doc_id>/members', methods=['GET'])
def list_members(doc_id):
    username = request.args.get('username', '').strip()
    db = get_db()
    role = get_user_role(db, doc_id, username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403
    doc = db.execute("SELECT owner FROM documents WHERE id=?", (doc_id,)).fetchone()
    members = [dict(r) for r in db.execute(
        "SELECT * FROM members WHERE document_id=? ORDER BY added_at ASC",
        (doc_id,)
    ).fetchall()]
    if doc:
        members.insert(0, {
            'id': 0,
            'document_id': doc_id,
            'username': doc['owner'],
            'role': 'owner',
            'added_by': '',
            'added_at': ''
        })
    return jsonify(members)


@app.route('/api/documents/<int:doc_id>/members', methods=['POST'])
def add_member(doc_id):
    data = request.get_json() or {}
    operator = data.get('operator', '').strip()
    if not operator:
        return jsonify({'error': 'Operator username required'}), 400

    db = get_db()
    doc = db.execute("SELECT owner FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not doc:
        return jsonify({'error': 'Document not found'}), 404
    if doc['owner'] != operator:
        return jsonify({'error': 'Only the owner can invite members'}), 403

    target_user = data.get('username', '').strip()
    target_role = data.get('role', 'viewer').strip()
    if not target_user:
        return jsonify({'error': 'Username is required'}), 400
    if target_role not in ROLES:
        return jsonify({'error': f'Invalid role. Must be one of: {ROLES}'}), 400
    if target_role == 'owner':
        return jsonify({'error': 'Cannot assign owner role via invitation'}), 400

    existing = db.execute(
        "SELECT id FROM members WHERE document_id=? AND username=?",
        (doc_id, target_user)
    ).fetchone()
    if existing:
        return jsonify({'error': 'User is already a member'}), 400
    if target_user == doc['owner']:
        return jsonify({'error': 'User is already the owner'}), 400

    now = now_iso()
    cur = db.execute(
        "INSERT INTO members (document_id, username, role, added_by, added_at) VALUES (?, ?, ?, ?, ?)",
        (doc_id, target_user, target_role, operator, now)
    )
    db.commit()
    row = db.execute("SELECT * FROM members WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route('/api/documents/<int:doc_id>/members/<username>', methods=['PUT'])
def update_member_role(doc_id, username):
    data = request.get_json() or {}
    operator = data.get('operator', '').strip()
    if not operator:
        return jsonify({'error': 'Operator username required'}), 400

    db = get_db()
    doc = db.execute("SELECT owner FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not doc:
        return jsonify({'error': 'Document not found'}), 404
    if doc['owner'] != operator:
        return jsonify({'error': 'Only the owner can adjust member roles'}), 403

    new_role = data.get('role', '').strip()
    if new_role not in ROLES:
        return jsonify({'error': f'Invalid role. Must be one of: {ROLES}'}), 400
    if new_role == 'owner':
        return jsonify({'error': 'Cannot assign owner role. Use ownership transfer instead.'}), 400
    if username == doc['owner']:
        return jsonify({'error': 'Cannot change owner role'}), 400

    member = db.execute(
        "SELECT * FROM members WHERE document_id=? AND username=?",
        (doc_id, username)
    ).fetchone()
    if not member:
        return jsonify({'error': 'Member not found'}), 404

    db.execute("UPDATE members SET role=? WHERE document_id=? AND username=?", (new_role, doc_id, username))
    db.commit()
    updated = db.execute(
        "SELECT * FROM members WHERE document_id=? AND username=?",
        (doc_id, username)
    ).fetchone()
    return jsonify(dict(updated))


@app.route('/api/documents/<int:doc_id>/members/<username>', methods=['DELETE'])
def remove_member(doc_id, username):
    data = request.get_json() or {}
    operator = data.get('operator', '').strip() or request.args.get('operator', '').strip()
    if not operator:
        return jsonify({'error': 'Operator username required'}), 400

    db = get_db()
    doc = db.execute("SELECT owner FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not doc:
        return jsonify({'error': 'Document not found'}), 404
    if doc['owner'] != operator:
        return jsonify({'error': 'Only the owner can remove members'}), 403
    if username == doc['owner']:
        return jsonify({'error': 'Cannot remove the owner'}), 400

    member = db.execute(
        "SELECT * FROM members WHERE document_id=? AND username=?",
        (doc_id, username)
    ).fetchone()
    if not member:
        return jsonify({'error': 'Member not found'}), 404

    db.execute("DELETE FROM members WHERE document_id=? AND username=?", (doc_id, username))
    db.commit()
    return jsonify({'status': 'ok'})


@app.route('/api/documents/<int:doc_id>/conflicts', methods=['GET'])
def list_conflicts(doc_id):
    username = request.args.get('username', '').strip()
    ok, err_resp, err_code = require_role_or_owner(doc_id, username, 'editor')
    if not ok:
        return err_resp, err_code
    db = get_db()
    rows = db.execute(
        "SELECT * FROM edit_conflicts WHERE document_id=? ORDER BY created_at DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.route('/api/conflicts/<int:conflict_id>/resolve', methods=['POST'])
def resolve_conflict(conflict_id):
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    db = get_db()
    row = db.execute("SELECT * FROM edit_conflicts WHERE id=?", (conflict_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Conflict not found'}), 404

    ok, err_resp, err_code = require_role_or_owner(row['document_id'], username, 'editor')
    if not ok:
        return err_resp, err_code

    now = now_iso()
    db.execute(
        "UPDATE edit_conflicts SET status='resolved', resolved_by=?, resolved_at=? WHERE id=?",
        (username, now, conflict_id)
    )
    db.commit()
    updated = db.execute("SELECT * FROM edit_conflicts WHERE id=?", (conflict_id,)).fetchone()
    return jsonify(row_to_dict(updated))


@app.route('/api/documents/<int:doc_id>/publish-requests', methods=['GET'])
def list_publish_requests(doc_id):
    username = request.args.get('username', '').strip()
    db = get_db()
    role = get_user_role(db, doc_id, username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403
    rows = db.execute(
        "SELECT * FROM publish_requests WHERE document_id=? ORDER BY created_at DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/documents/<int:doc_id>/publish-requests', methods=['POST'])
def submit_publish_request(doc_id):
    data = request.get_json() or {}
    requester = data.get('requester', '').strip()
    if not requester:
        return jsonify({'error': 'Requester username required'}), 400

    db = get_db()
    role = get_user_role(db, doc_id, requester)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403
    if role not in ('owner', 'editor'):
        return jsonify({'error': 'Only editors or owners can submit publish requests'}), 403

    unresolved_comments = db.execute(
        "SELECT COUNT(*) as cnt FROM comments WHERE document_id=? AND resolved=0",
        (doc_id,)
    ).fetchone()['cnt']
    if unresolved_comments > 0:
        return jsonify({'error': f'Cannot publish: {unresolved_comments} unresolved comment(s)'}), 400

    unresolved_conflicts = db.execute(
        "SELECT COUNT(*) as cnt FROM edit_conflicts WHERE document_id=? AND status='unresolved'",
        (doc_id,)
    ).fetchone()['cnt']
    if unresolved_conflicts > 0:
        return jsonify({'error': f'Cannot publish: {unresolved_conflicts} unresolved conflict(s)'}), 400

    rejected_pending = db.execute(
        "SELECT id FROM publish_requests WHERE document_id=? AND status='rejected' LIMIT 1",
        (doc_id,)
    ).fetchone()
    if rejected_pending:
        return jsonify({'error': 'Cannot publish: there is a previously rejected publish request'}), 400

    release_notes = data.get('release_notes', '').strip()
    now = now_iso()
    cur = db.execute(
        "INSERT INTO publish_requests (document_id, requester, status, release_notes, created_at) VALUES (?, ?, 'pending', ?, ?)",
        (doc_id, requester, release_notes, now)
    )
    db.commit()
    row = db.execute("SELECT * FROM publish_requests WHERE id=?", (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.route('/api/publish-requests/<int:request_id>/approve', methods=['POST'])
def approve_publish_request(request_id):
    data = request.get_json() or {}
    reviewer = data.get('reviewer', '').strip()
    if not reviewer:
        return jsonify({'error': 'Reviewer username required'}), 400

    db = get_db()
    pr = db.execute("SELECT * FROM publish_requests WHERE id=?", (request_id,)).fetchone()
    if not pr:
        return jsonify({'error': 'Publish request not found'}), 404
    if pr['status'] != 'pending':
        return jsonify({'error': f'Publish request is already {pr["status"]}'}), 400

    doc = db.execute("SELECT owner FROM documents WHERE id=?", (pr['document_id'],)).fetchone()
    if not doc or doc['owner'] != reviewer:
        return jsonify({'error': 'Only the owner can approve publish requests'}), 403

    unresolved_comments = db.execute(
        "SELECT COUNT(*) as cnt FROM comments WHERE document_id=? AND resolved=0",
        (pr['document_id'],)
    ).fetchone()['cnt']
    if unresolved_comments > 0:
        return jsonify({'error': f'Cannot approve: {unresolved_comments} unresolved comment(s)'}), 400

    unresolved_conflicts = db.execute(
        "SELECT COUNT(*) as cnt FROM edit_conflicts WHERE document_id=? AND status='unresolved'",
        (pr['document_id'],)
    ).fetchone()['cnt']
    if unresolved_conflicts > 0:
        return jsonify({'error': f'Cannot approve: {unresolved_conflicts} unresolved conflict(s)'}), 400

    now = now_iso()
    review_comment = data.get('review_comment', '').strip()

    db.execute(
        "UPDATE publish_requests SET status='approved', reviewer=?, review_comment=?, reviewed_at=? WHERE id=?",
        (reviewer, review_comment, now, request_id)
    )

    doc_row = db.execute("SELECT * FROM documents WHERE id=?", (pr['document_id'],)).fetchone()
    if doc_row:
        checksum = compute_checksum(doc_row['content'])
        db.execute(
            "INSERT INTO published_versions (document_id, version, title, content, tags, publisher, release_notes, published_at, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pr['document_id'], doc_row['version'], doc_row['title'], doc_row['content'],
             doc_row['tags'], reviewer, pr['release_notes'], now, checksum)
        )

    db.execute(
        "DELETE FROM publish_requests WHERE document_id=? AND status='rejected'",
        (pr['document_id'],)
    )

    db.commit()
    updated = db.execute("SELECT * FROM publish_requests WHERE id=?", (request_id,)).fetchone()
    return jsonify(dict(updated))


@app.route('/api/publish-requests/<int:request_id>/reject', methods=['POST'])
def reject_publish_request(request_id):
    data = request.get_json() or {}
    reviewer = data.get('reviewer', '').strip()
    if not reviewer:
        return jsonify({'error': 'Reviewer username required'}), 400

    db = get_db()
    pr = db.execute("SELECT * FROM publish_requests WHERE id=?", (request_id,)).fetchone()
    if not pr:
        return jsonify({'error': 'Publish request not found'}), 404
    if pr['status'] != 'pending':
        return jsonify({'error': f'Publish request is already {pr["status"]}'}), 400

    doc = db.execute("SELECT owner FROM documents WHERE id=?", (pr['document_id'],)).fetchone()
    if not doc or doc['owner'] != reviewer:
        return jsonify({'error': 'Only the owner can reject publish requests'}), 403

    now = now_iso()
    review_comment = data.get('review_comment', '').strip()

    db.execute(
        "UPDATE publish_requests SET status='rejected', reviewer=?, review_comment=?, reviewed_at=? WHERE id=?",
        (reviewer, review_comment, now, request_id)
    )
    db.commit()
    updated = db.execute("SELECT * FROM publish_requests WHERE id=?", (request_id,)).fetchone()
    return jsonify(dict(updated))


@app.route('/api/documents/<int:doc_id>/published-versions', methods=['GET'])
def list_published_versions(doc_id):
    username = request.args.get('username', '').strip()
    db = get_db()
    role = get_user_role(db, doc_id, username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403
    rows = db.execute(
        "SELECT * FROM published_versions WHERE document_id=? ORDER BY published_at DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.route('/api/documents/<int:doc_id>/published-versions/<int:pub_id>', methods=['GET'])
def get_published_version(doc_id, pub_id):
    username = request.args.get('username', '').strip()
    db = get_db()
    role = get_user_role(db, doc_id, username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403
    row = db.execute(
        "SELECT * FROM published_versions WHERE document_id=? AND id=?",
        (doc_id, pub_id)
    ).fetchone()
    if not row:
        return jsonify({'error': 'Published version not found'}), 404
    return jsonify(row_to_dict(row))


@app.route('/api/documents/<int:doc_id>/export', methods=['GET'])
def export_document(doc_id):
    username = request.args.get('username', '').strip()
    db = get_db()
    doc_row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not doc_row:
        return jsonify({'error': 'Document not found'}), 404

    role = get_user_role(db, doc_id, username)
    if role is None:
        return jsonify({'error': 'Access denied'}), 403

    doc = row_to_dict(doc_row)
    now = now_iso()

    export_data = {
        'exported_at': now,
        'exporter': username,
        'exporter_role': role,
        'document': {}
    }

    if role in ('owner', 'editor'):
        export_data['document'] = doc
        export_data['versions'] = [row_to_dict(r) for r in db.execute(
            "SELECT * FROM versions WHERE document_id=? ORDER BY version ASC",
            (doc_id,)
        ).fetchall()]
        export_data['comments'] = [dict(r) for r in db.execute(
            "SELECT * FROM comments WHERE document_id=? ORDER BY created_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['rollback_logs'] = [dict(r) for r in db.execute(
            "SELECT * FROM rollback_logs WHERE document_id=? ORDER BY created_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['members'] = [dict(r) for r in db.execute(
            "SELECT * FROM members WHERE document_id=? ORDER BY added_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['members'].insert(0, {
            'username': doc['owner'], 'role': 'owner'
        })
        export_data['publish_requests'] = [dict(r) for r in db.execute(
            "SELECT * FROM publish_requests WHERE document_id=? ORDER BY created_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['published_versions'] = [row_to_dict(r) for r in db.execute(
            "SELECT * FROM published_versions WHERE document_id=? ORDER BY published_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['edit_conflicts'] = [row_to_dict(r) for r in db.execute(
            "SELECT * FROM edit_conflicts WHERE document_id=? ORDER BY created_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['export_logs'] = [dict(r) for r in db.execute(
            "SELECT * FROM export_logs WHERE document_id=? ORDER BY exported_at ASC",
            (doc_id,)
        ).fetchall()]
    elif role == 'commenter':
        safe_doc = {
            'id': doc['id'],
            'title': doc['title'],
            'version': doc['version'],
            'updated_at': doc['updated_at'],
            'created_at': doc['created_at'],
            'tags': doc.get('tags', [])
        }
        export_data['document'] = safe_doc
        all_comments = [dict(r) for r in db.execute(
            "SELECT * FROM comments WHERE document_id=? ORDER BY created_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['comments'] = [c for c in all_comments if c['author'] == username]
        export_data['published_versions'] = [row_to_dict(r) for r in db.execute(
            "SELECT * FROM published_versions WHERE document_id=? ORDER BY published_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['members'] = [{'username': username, 'role': role}]
    elif role == 'viewer':
        safe_doc = {
            'id': doc['id'],
            'title': doc['title'],
            'version': doc['version'],
            'updated_at': doc['updated_at'],
            'created_at': doc['created_at'],
            'tags': doc.get('tags', [])
        }
        latest_pub = db.execute(
            "SELECT * FROM published_versions WHERE document_id=? ORDER BY published_at DESC LIMIT 1",
            (doc_id,)
        ).fetchone()
        if latest_pub:
            safe_doc['content'] = dict(latest_pub)['content']
            safe_doc['viewing_published_version'] = dict(latest_pub)['version']
        export_data['document'] = safe_doc
        export_data['published_versions'] = [row_to_dict(r) for r in db.execute(
            "SELECT * FROM published_versions WHERE document_id=? ORDER BY published_at ASC",
            (doc_id,)
        ).fetchall()]
        export_data['members'] = [{'username': username, 'role': role}]

    db.execute(
        "INSERT INTO export_logs (document_id, exporter, role, exported_at) VALUES (?, ?, ?, ?)",
        (doc_id, username, role, now)
    )
    db.commit()

    json_str = json.dumps(export_data, ensure_ascii=False, indent=2)
    safe_title = doc['title'].replace('/', '_').replace('\\', '_') or f'doc_{doc_id}'
    filename = f'{safe_title}_v{doc["version"]}_{role}_export.json'
    return Response(
        json_str,
        mimetype='application/json',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )


@app.route('/api/documents/<int:doc_id>/export-logs', methods=['GET'])
def list_export_logs(doc_id):
    username = request.args.get('username', '').strip()
    ok, err_resp, err_code = require_role_or_owner(doc_id, username, 'editor')
    if not ok:
        return err_resp, err_code
    db = get_db()
    rows = db.execute(
        "SELECT * FROM export_logs WHERE document_id=? ORDER BY exported_at DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/import', methods=['POST'])
def import_document():
    data = request.get_json() or {}
    export_data = data.get('data')
    if not export_data:
        return jsonify({'error': 'No data provided'}), 400
    db = get_db()
    doc = export_data.get('document', {})
    versions = export_data.get('versions', [])
    comments = export_data.get('comments', [])
    rollback_logs = export_data.get('rollback_logs', [])

    now = now_iso()
    title = doc.get('title', 'Imported Document')
    content = doc.get('content', '')
    tags = json.dumps(doc.get('tags', []), ensure_ascii=False)
    editor = doc.get('last_editor', 'importer')
    version = int(doc.get('version', 1))
    checksum = compute_checksum(content)
    owner = doc.get('owner', editor)

    cur = db.execute(
        "INSERT INTO documents (title, content, tags, last_editor, updated_at, created_at, version, checksum, owner) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (title, content, tags, editor, now, now, version, checksum, owner)
    )
    doc_id = cur.lastrowid

    for ver in sorted(versions, key=lambda v: v.get('version', 0)):
        v = int(ver.get('version', 1))
        db.execute(
            "INSERT INTO versions (document_id, version, title, content, tags, editor, created_at, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, v, ver.get('title', title), ver.get('content', ''),
             json.dumps(ver.get('tags', []), ensure_ascii=False),
             ver.get('editor', editor), ver.get('created_at', now),
             ver.get('checksum', compute_checksum(ver.get('content', ''))))
        )

    for c in comments:
        db.execute(
            "INSERT INTO comments (document_id, version, author, content, anchor_text, start_pos, end_pos, created_at, resolved) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, c.get('version'), c.get('author', 'anonymous'), c.get('content', ''),
             c.get('anchor_text', ''), int(c.get('start_pos', 0)), int(c.get('end_pos', 0)),
             c.get('created_at', now), 1 if c.get('resolved') else 0)
        )

    for rl in rollback_logs:
        db.execute(
            "INSERT INTO rollback_logs (document_id, from_version, to_version, operator, created_at) VALUES (?, ?, ?, ?, ?)",
            (doc_id, int(rl.get('from_version', 0)), int(rl.get('to_version', 0)),
             rl.get('operator', 'importer'), rl.get('created_at', now))
        )

    for m in export_data.get('members', []):
        if m.get('role') != 'owner' and m.get('username') != owner:
            db.execute(
                "INSERT OR IGNORE INTO members (document_id, username, role, added_by, added_at) VALUES (?, ?, ?, ?, ?)",
                (doc_id, m.get('username', ''), m.get('role', 'viewer'), 'importer', now)
            )

    for pv in export_data.get('published_versions', []):
        db.execute(
            "INSERT INTO published_versions (document_id, version, title, content, tags, publisher, release_notes, published_at, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, int(pv.get('version', 1)), pv.get('title', title), pv.get('content', ''),
             json.dumps(pv.get('tags', []), ensure_ascii=False),
             pv.get('publisher', ''), pv.get('release_notes', ''),
             pv.get('published_at', now), pv.get('checksum', compute_checksum(pv.get('content', ''))))
        )

    for pr in export_data.get('publish_requests', []):
        db.execute(
            "INSERT INTO publish_requests (document_id, requester, status, release_notes, reviewer, review_comment, reviewed_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, pr.get('requester', ''), pr.get('status', 'pending'),
             pr.get('release_notes', ''), pr.get('reviewer', ''),
             pr.get('review_comment', ''), pr.get('reviewed_at', ''),
             pr.get('created_at', now))
        )

    db.commit()
    updated = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    return jsonify({'status': 'ok', 'document': row_to_dict(updated)}), 201


if __name__ == '__main__':
    init_db()
    os.makedirs('static', exist_ok=True)
    app.run(host='0.0.0.0', port=5001, debug=False, use_reloader=False)
