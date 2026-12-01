"""Flask web UI for accessibility scanner"""

import asyncio
import json
import uuid
from datetime import datetime
from pathlib import Path
from threading import Thread

from flask import Flask, jsonify, render_template, request, send_file
import yaml

from .crawler import Crawler
from .scanner import AccessibilityScanner
from .pdf_scanner import PDFAccessibilityScanner
from .exporter import ResultExporter


app = Flask(__name__,
            template_folder='../../web/templates',
            static_folder='../../web/static')

REPORTS_DIR = Path(__file__).parent.parent.parent / "scan-results"
REPORTS_DIR.mkdir(exist_ok=True)

# In-memory scan tracking
scans = {}


@app.route("/")
def index():
    """Scan history page"""
    # Load past scans from disk
    past_scans = []

    if REPORTS_DIR.exists():
        for scan_dir in sorted(REPORTS_DIR.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if not scan_dir.is_dir():
                continue

            metadata_path = scan_dir / "metadata.json"
            if metadata_path.exists():
                with open(metadata_path) as f:
                    metadata = json.load(f)
                    metadata['scan_id'] = scan_dir.name
                    past_scans.append(metadata)

    return render_template("history.html", scans=past_scans)


@app.route("/new")
def new_scan():
    """New scan form"""
    return render_template("index.html")


@app.route("/new-pdf")
def new_pdf_scan():
    """New PDF scan form"""
    return render_template("index-pdf.html")


@app.route("/rerun/<scan_id>")
def rerun_scan(scan_id):
    """Prefill form with previous scan config"""
    metadata_path = REPORTS_DIR / scan_id / "metadata.json"

    if not metadata_path.exists():
        return "Scan not found", 404

    with open(metadata_path) as f:
        metadata = json.load(f)

    # Route to appropriate scan form based on type
    scan_type = metadata.get('scan_type', 'web')
    if scan_type == 'pdf':
        # PDF scans - for now just redirect to new PDF form
        # (could enhance to prefill with previous PDF URLs in future)
        return render_template("index-pdf.html")
    else:
        # Web scans - prefill with config
        return render_template("index.html", config=metadata.get('config', {}))


@app.route("/start-scan", methods=["POST"])
def start_scan():
    """Start new scan"""
    scan_id = uuid.uuid4().hex[:8]

    # DEBUG: Write form data to file for debugging
    import json
    debug_data = {}
    for key in request.form:
        value = request.form[key]
        if key == 'password' and value:
            debug_data[key] = f"***{value[-2:]}" if len(value) >= 2 else "***"
        else:
            debug_data[key] = value

    with open('/tmp/scan-form-debug.json', 'w') as f:
        json.dump(debug_data, f, indent=2)
        f.write(f"\n\nScan ID: {scan_id}\n")

    # Build config from form
    config = {
        "start_url": request.form["start_url"],
        "max_pages": int(request.form.get("max_pages", 50)),
        "headless": True,
        "wcag_level": request.form.get("wcag_level", "2.2"),
        "settle_ms": int(request.form.get("settle_ms", 0)),
    }

    # Auth if provided
    # Supports both credential-based and click-only (SSO/guest) authentication
    login_url = request.form.get("login_url")
    username = request.form.get("username")
    password = request.form.get("password")
    submit_selector = request.form.get("submit_selector")

    # Need either credentials OR a submit button to click
    has_credentials = login_url and username and password
    has_submit_only = login_url and submit_selector and not username

    if has_credentials or has_submit_only:
        config["authentication"] = {
            "login_url": login_url,
            "submit_selector": submit_selector or "button[type='submit']",
        }

        # Add credentials if provided (optional for click-only auth)
        if username and password:
            config["authentication"]["username"] = username
            config["authentication"]["password"] = password
            config["authentication"]["username_selector"] = request.form.get("username_selector") or "input[name='username']"
            config["authentication"]["password_selector"] = request.form.get("password_selector") or "input[name='password']"

        # Success indicator is always optional
        success_indicator = request.form.get("success_indicator", "").strip()
        if success_indicator:
            config["authentication"]["success_indicator"] = success_indicator

    # Init scan state
    scans[scan_id] = {
        "status": "running",
        "started": datetime.now().isoformat(),
        "progress": 0,
        "message": "Starting scan...",
        "config": config,
        "crawl": request.form.get("crawl") == "on",
    }

    # Start scan in background
    do_crawl = request.form.get("crawl") == "on"
    thread = Thread(target=run_scan, args=(scan_id, config, do_crawl))
    thread.daemon = True
    thread.start()

    return jsonify({"scan_id": scan_id})


@app.route("/start-pdf-scan", methods=["POST"])
def start_pdf_scan():
    """Start new PDF scan"""
    scan_id = uuid.uuid4().hex[:8]

    # Handle file upload or URL
    pdf_sources = []

    # File upload
    if 'pdf_file' in request.files:
        pdf_file = request.files['pdf_file']
        if pdf_file.filename:
            # Save uploaded file
            upload_dir = REPORTS_DIR / scan_id / "uploads"
            upload_dir.mkdir(parents=True, exist_ok=True)
            upload_path = upload_dir / pdf_file.filename
            pdf_file.save(upload_path)
            pdf_sources.append({"path": str(upload_path)})

    # URL
    pdf_url = request.form.get("pdf_url", "").strip()
    if pdf_url:
        pdf_sources.append({"url": pdf_url})

    # Batch URLs (newline-separated)
    pdf_urls = request.form.get("pdf_urls", "").strip()
    if pdf_urls:
        for line in pdf_urls.split('\n'):
            line = line.strip()
            if line and (line.startswith('http://') or line.startswith('https://')):
                pdf_sources.append({"url": line})

    if not pdf_sources:
        return jsonify({"error": "No PDF files or URLs provided"}), 400

    # Init scan state
    scans[scan_id] = {
        "status": "running",
        "started": datetime.now().isoformat(),
        "progress": 0,
        "message": "Starting PDF scan...",
        "scan_type": "pdf",
        "total_pdfs": len(pdf_sources),
        "pdfs_scanned": 0,
    }

    # Start scan in background
    thread = Thread(target=run_pdf_scan, args=(scan_id, pdf_sources))
    thread.daemon = True
    thread.start()

    return jsonify({"scan_id": scan_id})


@app.route("/api/status/<scan_id>")
def status(scan_id):
    """Get scan status"""
    if scan_id not in scans:
        return jsonify({"error": "Scan not found"}), 404

    return jsonify(scans[scan_id])


@app.route("/api/cancel/<scan_id>", methods=["POST"])
def cancel_scan(scan_id):
    """Cancel running scan"""
    if scan_id not in scans:
        return jsonify({"error": "Scan not found"}), 404

    scan = scans[scan_id]
    if scan["status"] == "running":
        scans[scan_id].update({
            "status": "cancelled",
            "message": "Scan cancelled by user",
            "completed": datetime.now().isoformat()
        })
        return jsonify({"status": "cancelled"})

    return jsonify({"error": "Scan not running"}), 400


@app.route("/results/<scan_id>")
def results(scan_id):
    """Results page"""
    # Check in-memory first
    if scan_id in scans:
        scan = scans[scan_id]
        if scan["status"] != "complete":
            return render_template("progress.html", scan_id=scan_id)
    else:
        # Try to load from disk
        metadata_path = REPORTS_DIR / scan_id / "metadata.json"
        if not metadata_path.exists():
            return "Scan not found", 404

        with open(metadata_path) as f:
            metadata = json.load(f)

        if metadata.get("status") != "complete":
            return "Scan not complete or failed", 404

    # Load results
    results_path = REPORTS_DIR / scan_id / "violations.json"
    if results_path.exists():
        with open(results_path) as f:
            data = json.load(f)
    else:
        data = {"pages": []}

    return render_template("results.html", scan_id=scan_id, data=data)


@app.route("/download/<scan_id>/<filename>")
def download(scan_id, filename):
    """Download result file"""
    allowed = ["violations.csv", "violations.json", "violations.md", "jira-tickets.md"]
    if filename not in allowed:
        return "Invalid file", 400

    file_path = REPORTS_DIR / scan_id / filename
    if not file_path.exists():
        return "File not found", 404

    return send_file(file_path, as_attachment=True)


def run_scan(scan_id: str, config: dict, crawl: bool):
    """Run scan in background thread"""
    try:
        # DEBUG: Log config (temporarily for troubleshooting)
        import json
        debug_config = {k: v for k, v in config.items() if k != 'authentication'}
        if 'authentication' in config:
            debug_config['authentication'] = {
                'login_url': config['authentication'].get('login_url'),
                'username': config['authentication'].get('username'),
                'password': '***' + (config['authentication'].get('password', '')[-2:] if config['authentication'].get('password') else ''),
                'has_selectors': bool(config['authentication'].get('username_selector'))
            }
        print(f"\n🐛 DEBUG - Scan {scan_id} config:", json.dumps(debug_config, indent=2))

        # Discover URLs
        if crawl:
            scans[scan_id]["message"] = "Discovering pages..."
            scans[scan_id]["progress"] = 10
            scans[scan_id]["pages_discovered"] = 0

            def update_crawl_progress(discovered_count: int):
                scans[scan_id]["pages_discovered"] = discovered_count
                scans[scan_id]["message"] = f"Discovering pages... found {discovered_count}"

            crawler = Crawler(config)
            urls = asyncio.run(crawler.crawl(progress_callback=update_crawl_progress))

            scans[scan_id]["message"] = f"Found {len(urls)} pages, scanning..."
            scans[scan_id]["progress"] = 30
        else:
            urls = [config["start_url"]]

        # Initialize scan tracking
        scans[scan_id]["total_pages"] = len(urls)
        scans[scan_id]["pages_scanned"] = 0

        # Progress callback
        def update_scan_progress(pages_done: int, total: int):
            scans[scan_id]["pages_scanned"] = pages_done
            # Progress: 30-90% for scanning phase
            scan_progress = int(30 + (pages_done / total) * 60)
            scans[scan_id]["progress"] = scan_progress
            scans[scan_id]["message"] = f"Scanning page {pages_done} of {total}..."

        # Scan
        scans[scan_id]["message"] = "Running accessibility scans..."
        scans[scan_id]["progress"] = 30

        scanner = AccessibilityScanner(config)
        results = asyncio.run(scanner.scan(urls, progress_callback=update_scan_progress))

        # Export
        scans[scan_id]["message"] = "Generating reports..."
        scans[scan_id]["progress"] = 80

        output_dir = REPORTS_DIR / scan_id
        exporter = ResultExporter(results, output_dir)
        exporter.export_all()
        summary = exporter.get_summary()

        # Complete
        scans[scan_id].update({
            "status": "complete",
            "progress": 100,
            "message": "Scan complete!",
            "completed": datetime.now().isoformat(),
            "summary": summary
        })

        # Save metadata for history
        metadata = {
            "status": "complete",
            "started": scans[scan_id]["started"],
            "completed": datetime.now().isoformat(),
            "summary": summary,
            "config": {
                "start_url": config.get("start_url"),
                "max_pages": config.get("max_pages"),
                "crawl": crawl,
                "wcag_level": config.get("wcag_level", "2.2"),
            }
        }

        metadata_path = output_dir / "metadata.json"
        with open(metadata_path, 'w') as f:
            json.dump(metadata, f, indent=2)

    except Exception as e:
        scans[scan_id].update({
            "status": "failed",
            "message": f"Error: {str(e)}",
            "error": str(e)
        })

        # Save failed metadata
        output_dir = REPORTS_DIR / scan_id
        output_dir.mkdir(parents=True, exist_ok=True)

        metadata = {
            "status": "failed",
            "started": scans[scan_id].get("started", datetime.now().isoformat()),
            "completed": datetime.now().isoformat(),
            "error": str(e),
            "config": {
                "start_url": config.get("start_url"),
                "max_pages": config.get("max_pages"),
                "crawl": crawl,
                "wcag_level": config.get("wcag_level", "2.2"),
            }
        }

        metadata_path = output_dir / "metadata.json"
        with open(metadata_path, 'w') as f:
            json.dump(metadata, f, indent=2)


def run_pdf_scan(scan_id: str, pdf_sources: list):
    """Run PDF scan in background thread"""
    try:
        scans[scan_id]["message"] = f"Scanning {len(pdf_sources)} PDF(s)..."
        scans[scan_id]["progress"] = 10

        # Progress callback
        def update_scan_progress(pdfs_done: int, total: int):
            scans[scan_id]["pdfs_scanned"] = pdfs_done
            # Progress: 10-90% for scanning phase
            scan_progress = int(10 + (pdfs_done / total) * 80)
            scans[scan_id]["progress"] = scan_progress
            scans[scan_id]["message"] = f"Scanning PDF {pdfs_done} of {total}..."

        # Scan
        config = {}  # PDF scanner config (can add settings later)
        scanner = PDFAccessibilityScanner(config)
        results = asyncio.run(scanner.scan(pdf_sources, progress_callback=update_scan_progress))

        # Export
        scans[scan_id]["message"] = "Generating reports..."
        scans[scan_id]["progress"] = 90

        output_dir = REPORTS_DIR / scan_id
        exporter = ResultExporter(results, output_dir, is_pdf=True)
        exporter.export_all()
        summary = exporter.get_summary()

        # Complete
        scans[scan_id].update({
            "status": "complete",
            "progress": 100,
            "message": "PDF scan complete!",
            "completed": datetime.now().isoformat(),
            "summary": summary
        })

        # Save metadata for history
        metadata = {
            "status": "complete",
            "scan_type": "pdf",
            "started": scans[scan_id]["started"],
            "completed": datetime.now().isoformat(),
            "summary": summary,
            "total_pdfs": len(pdf_sources),
        }

        metadata_path = output_dir / "metadata.json"
        with open(metadata_path, 'w') as f:
            json.dump(metadata, f, indent=2)

    except Exception as e:
        scans[scan_id].update({
            "status": "failed",
            "message": f"Error: {str(e)}",
            "error": str(e)
        })

        # Save failed metadata
        output_dir = REPORTS_DIR / scan_id
        output_dir.mkdir(parents=True, exist_ok=True)

        metadata = {
            "status": "failed",
            "scan_type": "pdf",
            "started": scans[scan_id].get("started", datetime.now().isoformat()),
            "completed": datetime.now().isoformat(),
            "error": str(e),
            "total_pdfs": len(pdf_sources),
        }

        metadata_path = output_dir / "metadata.json"
        with open(metadata_path, 'w') as f:
            json.dump(metadata, f, indent=2)


if __name__ == "__main__":
    app.run(debug=True)
