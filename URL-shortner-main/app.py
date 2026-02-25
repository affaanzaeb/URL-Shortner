from flask import Flask, render_template, request, redirect, abort, Response
import sqlite3
import string
import random
import requests
from bs4 import BeautifulSoup
from urllib.parse import urljoin
from datetime import datetime, timedelta

app = Flask(__name__)

def get_db_connection():
    conn = sqlite3.connect('urls.db')
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db_connection()
    conn.execute('''CREATE TABLE IF NOT EXISTS urls
                    (id INTEGER PRIMARY KEY AUTOINCREMENT,
                     original_url TEXT NOT NULL,
                     short_url TEXT UNIQUE NOT NULL,
                     password TEXT,
                     count INTEGER DEFAULT 0)''')
    # Best-effort add expires_at column if missing
    try:
        conn.execute('ALTER TABLE urls ADD COLUMN expires_at TEXT')
        conn.commit()
    except sqlite3.OperationalError:
        # Column likely exists; ignore
        pass
    conn.close()

def generate_short_url():
    characters = string.ascii_letters + string.digits
    return ''.join(random.choice(characters) for _ in range(6))

def proxy_request(url, revoke_path=None, closed_path=None):
    try:
        resp = requests.get(url)
        content_type = resp.headers.get('Content-Type', '')
        
        if 'text/html' in content_type:
            return modify_html(resp.text, url, revoke_path=revoke_path, closed_path=closed_path)
        else:
            return resp.content, content_type
    except requests.RequestException as e:
        return f"Error: {str(e)}", "text/plain"

def modify_html(html, base_url, revoke_path=None, closed_path=None):
    soup = BeautifulSoup(html, 'html.parser')
   
    for tag in soup.find_all(['a', 'link', 'script', 'img']):
        for attr in ['href', 'src']:
            if tag.has_attr(attr):
                tag[attr] = urljoin(base_url, tag[attr])
    
   
    base_tag = soup.new_tag('base', href=base_url)
    if soup.head is None:
        soup.html.insert(0, soup.new_tag('head'))
    soup.head.insert(0, base_tag)
    # Inject anti-screenshot stylesheet
    css_tag = soup.new_tag('link', rel='stylesheet', href='/static/proxy.css')
    soup.head.append(css_tag)
    
    proxy_script = soup.new_tag('script')
    # Ensure body exists before inserting overlay
    if soup.body is None:
        soup.html.append(soup.new_tag('body'))
    # Insert overlay element at top of body
    overlay_div = soup.new_tag('div', id='anti-capture-overlay', **{'class': 'anti-capture-overlay'})
    soup.body.insert(0, overlay_div)

    proxy_script.string = (
        '''\n    (function() {\n        // Route subsequent fetches through the proxy\n        var originalFetch = window.fetch;\n        window.fetch = function(input, init) {\n            if (typeof input === 'string') {\n                input = '/proxy_fetch?url=' + encodeURIComponent(input);\n            }\n            return originalFetch.apply(this, arguments);\n        };\n\n        // Overlay control\n        var overlay = document.getElementById('anti-capture-overlay');\n        function showOverlay(ms) {\n            if (!overlay) return;\n            overlay.classList.add('on');\n            if (ms) {\n                clearTimeout(showOverlay._t);\n                showOverlay._t = setTimeout(function() {\n                    overlay.classList.remove('on');\n                }, ms);\n            }\n        }\n        function hideOverlay() {\n            if (!overlay) return;\n            overlay.classList.remove('on');\n        }\n\n        // Basic anti-screenshot/anti-copy measures\n        document.addEventListener('contextmenu', function(e) { e.preventDefault(); }, { capture: true });\n        document.addEventListener('copy', function(e) { e.preventDefault(); }, { capture: true });\n        document.addEventListener('cut', function(e) { e.preventDefault(); }, { capture: true });\n\n        // Discourage printing (CSS @media print also hides content)\n        document.addEventListener('beforeprint', function() { showOverlay(); }, { capture: true });\n        document.addEventListener('keydown', function(e) {\n            // Block Ctrl/Cmd+P\n            if ((e.ctrlKey || e.metaKey) && (e.key === 'p' || e.key === 'P')) {\n                e.preventDefault();\n                e.stopPropagation();\n                showOverlay(3000);\n            }\n            // macOS common screenshot shortcuts: Cmd+Shift+3/4/5\n            if (e.metaKey && e.shiftKey && (e.key === '3' || e.key === '4' || e.key === '5')) {\n                showOverlay(3000);\n            }\n            // Some browsers expose PrintScreen key (not reliable)\n            if (e.key && e.key.toLowerCase() === 'printscreen') {\n                showOverlay(3000);\n            }\n        }, { capture: true });\n\n        // Blur/tab-switch → overlay\n        window.addEventListener('blur', function() { showOverlay(); }, true);\n        document.addEventListener('visibilitychange', function() {\n            if (document.visibilityState === 'hidden') {\n                showOverlay();\n            }\n        }, true);\n\n        // Detect devtools heuristically and blur via CSS class + overlay\n        function updateDevtoolsState() {\n            var threshold = 160; // heuristic gap\n            var devtoolsLikely = (\n                Math.abs(window.outerWidth - window.innerWidth) > threshold ||\n                Math.abs(window.outerHeight - window.innerHeight) > threshold\n            );\n            if (devtoolsLikely) {\n                document.body.classList.add('dev-tools-open');\n                showOverlay();\n            } else {\n                document.body.classList.remove('dev-tools-open');\n            }\n        }\n        updateDevtoolsState();\n        setInterval(updateDevtoolsState, 1000);\n'''
        + ("\n        var REVOKE_PATH = '" + revoke_path + "';\n        var CLOSED_PATH = '" + closed_path + "';\n        var didRevoke = false;\n        function revokeAndClose() {\n            if (didRevoke || !REVOKE_PATH) return;\n            didRevoke = true;\n            try {\n                fetch(REVOKE_PATH, { method: 'POST', credentials: 'same-origin' }).catch(function(){});\n            } catch (e) {}\n            showOverlay();\n            if (CLOSED_PATH) {\n                window.location.replace(CLOSED_PATH);\n            } else {\n                document.documentElement.innerHTML = '';\n            }\n        }\n        window.addEventListener('blur', revokeAndClose, true);\n        document.addEventListener('visibilitychange', function() {\n            if (document.visibilityState === 'hidden') {\n                revokeAndClose();\n            }\n        }, true);\n" if revoke_path else '')
        + '''\n    })();\n    '''
    )
    soup.body.append(proxy_script)
    
    return str(soup), 'text/html'

@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == 'POST':
        original_url = request.form['original_url']
        custom_path = request.form['custom_path']
        password_protected = 'password_protected' in request.form
        password = request.form['password'] if password_protected else None

        if custom_path:
            short_url = custom_path
        else:
            short_url = generate_short_url()

        conn = get_db_connection()
        existing_url = conn.execute('SELECT * FROM urls WHERE short_url = ?', (short_url,)).fetchone()
        if existing_url:
            conn.close()
            return render_template('index.html', error="Custom path already exists. Please choose another.")

        # default expiry: 10 minutes
        expires_at = (datetime.utcnow() + timedelta(minutes=10)).isoformat()
        conn.execute('INSERT INTO urls (original_url, short_url, password, expires_at) VALUES (?, ?, ?, ?)',
                     (original_url, short_url, password, expires_at))
        conn.commit()
        conn.close()

        shortened_url = request.host_url + 'proxy/' + short_url
        return render_template('index.html', shortened_url=shortened_url)

    return render_template('index.html')

@app.route('/proxy/<short_url>', methods=['GET', 'POST'])
def proxy_url(short_url):
    conn = get_db_connection()
    url = conn.execute('SELECT * FROM urls WHERE short_url = ?', (short_url,)).fetchone()
    
    if url is None:
        conn.close()
        abort(404)
    
    # Time-based expiry enforcement
    expires_at = url['expires_at']
    if expires_at:
        try:
            if datetime.utcnow() > datetime.fromisoformat(expires_at):
                conn.close()
                abort(410)
        except ValueError:
            # malformed timestamp; treat as expired for safety
            conn.close()
            abort(410)

    if url['count'] > 0:
        conn.close()
        abort(410)  # Gone - link has expired

    if url['password']:
        if request.method == 'POST':
            if request.form['password'] == url['password']:
                conn.execute('UPDATE urls SET count = count + 1 WHERE short_url = ?', (short_url,))
                conn.commit()
                conn.close()
                
                content, content_type = proxy_request(
                    url['original_url'],
                    revoke_path=f"/revoke/{short_url}",
                    closed_path=f"/proxy/{short_url}"
                )
                return Response(content, content_type=content_type)
            else:
                conn.close()
                return render_template('redirect.html', error="Incorrect password")
        else:
            conn.close()
            return render_template('redirect.html')
    else:
        conn.execute('UPDATE urls SET count = count + 1 WHERE short_url = ?', (short_url,))
        conn.commit()
        conn.close()
        content, content_type = proxy_request(
            url['original_url'],
            revoke_path=f"/revoke/{short_url}",
            closed_path=f"/proxy/{short_url}"
        )
        return Response(content, content_type=content_type)

@app.route('/proxy_fetch')
def proxy_fetch():
    url = request.args.get('url')
    if not url:
        abort(400)
    
    content, content_type = proxy_request(url)
    return Response(content, content_type=content_type)

@app.route('/revoke/<short_url>', methods=['POST'])
def revoke_link(short_url):
    conn = get_db_connection()
    try:
        # Mark as used (one-time) so subsequent visits return 410
        conn.execute('UPDATE urls SET count = 1 WHERE short_url = ?', (short_url,))
        conn.commit()
    finally:
        conn.close()
    return ('', 204)

if __name__ == '__main__':
    init_db()
    app.run(debug=True, port=5005)