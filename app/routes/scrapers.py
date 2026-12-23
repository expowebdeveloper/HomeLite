"""Scraper activity, log streaming and the status report."""

from app.repositories import DatabaseManager
from flask import Blueprint, request, jsonify
from flask_login import login_required, current_user
from app.extensions import db_manager
from app.utils.formatting import display_source_name
from app.services.auth_service import scraper_access_required, report_access_required

bp = Blueprint('scrapers', __name__)


@bp.route('/api/scrapers/activity', methods=['GET'])
@login_required
@scraper_access_required
def scrapers_activity():
    """Current state of every scraper run, for live polling.

    Data is published by the scraper application into `scrape_runs` /
    `scrape_logs`; this endpoint only reads it.
    """
    data = db_manager.get_scraper_activity(limit=int(request.args.get('limit', 25)))

    for run in data.get('runs', []):
        run['display_source'] = display_source_name(run.get('source_name'))

    # Which scrapers have never reported a run at all?
    # Use only the source values that actually exist in `properties` — the legacy
    # aliases in SOURCE_NAME_MAPPING would otherwise show up as phantom duplicates
    # (e.g. both 'QuintaProperty' and 'QuintapropertyScraper' -> "Quinta").
    reported = set(data.get('reported_sources') or [r['source_name'] for r in data.get('runs', [])])
    data['never_reported'] = [
        {'source': s, 'display_source': display_source_name(s)}
        for s in db_manager.get_sources() if s not in reported
    ]
    data['stale_after_seconds'] = DatabaseManager.STALE_HEARTBEAT_SECONDS
    return jsonify(data)


@bp.route('/api/scrapers/logs/<int:run_id>', methods=['GET'])
@login_required
@scraper_access_required
def scraper_run_logs(run_id):
    """Log lines for one run.

    Behaves like a terminal:
      * no params            -> the MOST RECENT lines (tail), so you always see the end
                                of the scrape (including "Scraping completed")
      * ?after_id=<last seen> -> incremental poll: only lines newer than that
      * ?before_id=<first seen> -> "load earlier": the chunk above what you have
    """
    after_id = int(request.args.get('after_id', 0))
    before_id = request.args.get('before_id', type=int)
    level = request.args.get('level') or None
    limit = min(int(request.args.get('limit', 500)), 2000)

    result = db_manager.get_scrape_logs(
        run_id, after_id=after_id, before_id=before_id, level=level, limit=limit)
    result['run_id'] = run_id
    return jsonify(result)


@bp.route('/api/reports/status', methods=['GET'])
@login_required
def status_report():
    if getattr(current_user, 'role', '') != 'super_admin':
        return jsonify({'error': 'Forbidden: Super Admin access required.'}), 403
    """Status + market-movement figures, optionally scoped to a date range.

    Movement figures (sold / delisted / new listings) come from
    property_status_history, which is populated by the scraper.
    """
    date_from = (request.args.get('date_from') or '').strip() or None
    date_to = (request.args.get('date_to') or '').strip() or None

    report = db_manager.get_status_report(date_from=date_from, date_to=date_to)
    if not report:
        return jsonify({'error': 'Could not build the status report'}), 500

    # Attach friendly agent names for display
    for row in report.get('by_source', []):
        row['display_source'] = display_source_name(row['source'])
    for row in report.get('sold_properties', []):
        row['display_source'] = display_source_name(row.get('source'))
    for change in report.get('recent_changes', []):
        change['display_source'] = display_source_name(change.get('source'))

    report['scrape_runs'] = db_manager.get_scrape_runs(limit=10)
    return jsonify(report)


@bp.route('/api/scrapers/run', methods=['POST'])
@login_required
@scraper_access_required
def run_scraper_now():
    """Trigger a single agency scraper manually (local/configured runner)."""
    import os
    import subprocess
    if getattr(current_user, 'role', '') not in ('super_admin', 'sub_admin'):
        return jsonify({'error': 'Forbidden: Admin access required to run scrapers.'}), 403

    payload = request.json or {}
    source_name = (payload.get('source_name') or '').strip()
    if not source_name:
        return jsonify({'error': 'source_name is required'}), 400

    # Prevent duplicate simultaneous execution of the same agency
    activity = db_manager.get_scraper_activity(limit=50)
    for r in activity.get('runs', []):
        if r.get('source_name') == source_name and r.get('live_status') == 'running':
            return jsonify({'error': f'{source_name} is already running.'}), 409

    scraper_class = 'QuintapropertyScraper' if source_name == 'QuintaProperty' else source_name
    scraper_dir = os.getenv('SCRAPER_PRO_DIR') or os.path.abspath(
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), '..', 'scraper-pro')
    )
    runner = os.path.join(scraper_dir, 'run_all_scrapers.py')
    if not os.path.exists(runner):
        return jsonify({'error': 'Scraper runner not found in configured SCRAPER_PRO_DIR.'}), 404

    py_bin = os.path.join(scraper_dir, 'venv', 'bin', 'python')
    if not os.path.exists(py_bin):
        py_bin = 'python3'

    subprocess.Popen(
        [py_bin, runner, '--triggered-by', 'manual', '--scrapers', scraper_class],
        cwd=scraper_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return jsonify({'status': 'started', 'source_name': source_name, 'scraper_class': scraper_class}), 202


@bp.route('/api/scrapers/retry-failed', methods=['POST'])
@login_required
@scraper_access_required
def retry_failed_scrapers():
    """Retry all agencies whose latest run is failed/suspect (excluding running/completed)."""
    import os
    import subprocess
    if getattr(current_user, 'role', '') not in ('super_admin', 'sub_admin'):
        return jsonify({'error': 'Forbidden: Admin access required to retry scrapers.'}), 403

    activity = db_manager.get_scraper_activity(limit=100)
    latest_by_source = {}
    for r in activity.get('runs', []):
        src = r.get('source_name')
        if src and src not in latest_by_source:
            latest_by_source[src] = r

    eligible = [
        src for src, r in latest_by_source.items()
        if r.get('live_status') in ('failed', 'suspect', 'stalled')
    ]
    if not eligible:
        return jsonify({'status': 'noop', 'message': 'No failed scrapers eligible for retry.', 'retried': []}), 200

    scraper_classes = ['QuintapropertyScraper' if s == 'QuintaProperty' else s for s in eligible]
    scraper_dir = os.getenv('SCRAPER_PRO_DIR') or os.path.abspath(
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), '..', 'scraper-pro')
    )
    runner = os.path.join(scraper_dir, 'run_all_scrapers.py')
    if not os.path.exists(runner):
        return jsonify({'error': 'Scraper runner not found in configured SCRAPER_PRO_DIR.'}), 404

    py_bin = os.path.join(scraper_dir, 'venv', 'bin', 'python')
    if not os.path.exists(py_bin):
        py_bin = 'python3'

    subprocess.Popen(
        [py_bin, runner, '--triggered-by', 'manual', '--scrapers', *scraper_classes],
        cwd=scraper_dir,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return jsonify({'status': 'started', 'retried': eligible}), 202
