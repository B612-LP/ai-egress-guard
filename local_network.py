"""Fault-only Internet check. No proxy, credentials, response bodies or redirects."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import time

ENDPOINTS = ('https://www.baidu.com/', 'https://www.qq.com/')


def reachable(run, url):
    result = run(['/usr/bin/curl', '-q', '-sS', '--noproxy', '*', '--head',
                  '--connect-timeout', '2', '-m', '2', '-o', '/dev/null',
                  '-w', '%{http_code}', url], 3)
    # A valid HTTPS response (even a site policy error) proves connectivity.
    return not result.returncode and result.stdout.isdigit() and 100 <= int(result.stdout) < 600


def online(run, log):
    start = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=len(ENDPOINTS))
    try:
        jobs = [pool.submit(reachable, run, url) for url in ENDPOINTS]
        connected = any(job.result() for job in as_completed(jobs))
    finally:
        # A slow second HEAD is time-bounded and has no access to the selector.
        pool.shutdown(wait=False)
    log('internet_check', online=connected, elapsed_ms=round((time.monotonic()-start)*1000))
    return connected
