import sqlite3
import json
import difflib
import os
import hashlib
from datetime import datetime
from flask import Flask, request, jsonify, g, send_from_directory, Response

app = Flask(__name__, static_folder='static', static_url_path='')
DATABASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs.db')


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
        checksum TEXT DEFAULT ''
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
    ''')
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

    diff = difflib.unified_diff(lines_old, lines_server, fromfile='server', tofile='yours', lineterm='')
    server_diff = list(diff)

    diff2 = difflib.unified_diff(lines_old, lines_user, fromfile='base', tofile='user', lineterm='')
    user_diff = list(diff2)

    merged = []
    matcher = difflib.SequenceMatcher(None, lines_user, lines_server)
    conflict_blocks = []
    idx = 0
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
            idx += 1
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


@app.route('/')
def index():
    return send_from_directory('static', 'index.html')


@app.route('/api/documents', methods=['GET'])
def list_documents():
    tag = request.args.get('tag', '').strip()
    db = get_db()
    if tag:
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
        "INSERT INTO documents (title, content, tags, last_editor, updated_at, created_at, version, checksum) VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
        (title, content, json.dumps(tags, ensure_ascii=False), editor, now, now, checksum)
    )
    doc_id = cur.lastrowid
    db.execute(
        "INSERT INTO versions (document_id, version, title, content, tags, editor, created_at, checksum) VALUES (?, 1, ?, ?, ?, ?, ?, ?)",
        (doc_id, title, content, json.dumps(tags, ensure_ascii=False), editor, now, checksum)
    )
    db.commit()
    row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    return jsonify(row_to_dict(row)), 201


@app.route('/api/documents/<int:doc_id>', methods=['GET'])
def get_document(doc_id):
    db = get_db()
    row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Document not found'}), 404
    return jsonify(row_to_dict(row))


@app.route('/api/documents/<int:doc_id>', methods=['PUT'])
def update_document(doc_id):
    data = request.get_json() or {}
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
    editor = data.get('editor', 'anonymous').strip() or 'anonymous'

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
    return jsonify({'status': 'ok', 'document': row_to_dict(updated)})


@app.route('/api/documents/<int:doc_id>', methods=['DELETE'])
def delete_document(doc_id):
    db = get_db()
    row = db.execute("SELECT id FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Document not found'}), 404
    db.execute("DELETE FROM documents WHERE id=?", (doc_id,))
    db.commit()
    return jsonify({'status': 'ok'})


@app.route('/api/documents/<int:doc_id>/versions', methods=['GET'])
def list_versions(doc_id):
    db = get_db()
    rows = db.execute(
        "SELECT * FROM versions WHERE document_id=? ORDER BY version DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([row_to_dict(r) for r in rows])


@app.route('/api/documents/<int:doc_id>/versions/<int:version>', methods=['GET'])
def get_version(doc_id, version):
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
    target_version = int(data.get('version'))
    operator = data.get('operator', 'anonymous').strip() or 'anonymous'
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
    db = get_db()
    rows = db.execute(
        "SELECT * FROM rollback_logs WHERE document_id=? ORDER BY created_at DESC",
        (doc_id,)
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route('/api/documents/<int:doc_id>/comments', methods=['GET'])
def list_comments(doc_id):
    db = get_db()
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
    return jsonify([dict(r) for r in rows])


@app.route('/api/documents/<int:doc_id>/comments', methods=['POST'])
def create_comment(doc_id):
    data = request.get_json() or {}
    author = data.get('author', 'anonymous').strip() or 'anonymous'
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
    db = get_db()
    row = db.execute("SELECT * FROM comments WHERE id=?", (comment_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Comment not found'}), 404
    resolved = data.get('resolved', row['resolved'])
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
    db = get_db()
    row = db.execute("SELECT id FROM comments WHERE id=?", (comment_id,)).fetchone()
    if not row:
        return jsonify({'error': 'Comment not found'}), 404
    db.execute("DELETE FROM comments WHERE id=?", (comment_id,))
    db.commit()
    return jsonify({'status': 'ok'})


@app.route('/api/documents/<int:doc_id>/export', methods=['GET'])
def export_document(doc_id):
    db = get_db()
    doc_row = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not doc_row:
        return jsonify({'error': 'Document not found'}), 404
    doc = row_to_dict(doc_row)
    versions = [row_to_dict(r) for r in db.execute(
        "SELECT * FROM versions WHERE document_id=? ORDER BY version ASC",
        (doc_id,)
    ).fetchall()]
    comments = [dict(r) for r in db.execute(
        "SELECT * FROM comments WHERE document_id=? ORDER BY created_at ASC",
        (doc_id,)
    ).fetchall()]
    rollback_logs = [dict(r) for r in db.execute(
        "SELECT * FROM rollback_logs WHERE document_id=? ORDER BY created_at ASC",
        (doc_id,)
    ).fetchall()]

    export_data = {
        'exported_at': now_iso(),
        'document': doc,
        'versions': versions,
        'comments': comments,
        'rollback_logs': rollback_logs
    }

    json_str = json.dumps(export_data, ensure_ascii=False, indent=2)
    safe_title = doc['title'].replace('/', '_').replace('\\', '_') or f'doc_{doc_id}'
    filename = f'{safe_title}_v{doc["version"]}_export.json'
    return Response(
        json_str,
        mimetype='application/json',
        headers={'Content-Disposition': f'attachment; filename="{filename}"'}
    )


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

    cur = db.execute(
        "INSERT INTO documents (title, content, tags, last_editor, updated_at, created_at, version, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (title, content, tags, editor, now, now, version, checksum)
    )
    doc_id = cur.lastrowid

    version_map = {}
    for ver in sorted(versions, key=lambda v: v.get('version', 0)):
        v = int(ver.get('version', 1))
        cur = db.execute(
            "INSERT INTO versions (document_id, version, title, content, tags, editor, created_at, checksum) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, v, ver.get('title', title), ver.get('content', ''),
             json.dumps(ver.get('tags', []), ensure_ascii=False),
             ver.get('editor', editor), ver.get('created_at', now),
             ver.get('checksum', compute_checksum(ver.get('content', ''))))
        )
        version_map[v] = cur.lastrowid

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

    db.commit()
    updated = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    return jsonify({'status': 'ok', 'document': row_to_dict(updated)}), 201


if __name__ == '__main__':
    init_db()
    os.makedirs('static', exist_ok=True)
    app.run(host='0.0.0.0', port=5001, debug=False, use_reloader=False)
