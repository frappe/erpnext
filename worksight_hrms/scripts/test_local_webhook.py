#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from datetime import datetime


def send_signed_webhook(base_url: str, webhook_secret: str, payload: dict) -> dict:
	endpoint = f"{base_url.rstrip('/')}/api/method/worksight_hrms.api.webhook.receive_checkin"
	body_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
	ts = str(int(time.time()))
	signed_payload = f"{ts}.".encode("utf-8") + body_bytes
	sig_hex = hmac.new(webhook_secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
	sig_header = f"t={ts},v1={sig_hex}"

	req = urllib.request.Request(
		endpoint,
		data=body_bytes,
		method="POST",
		headers={
			"Content-Type": "application/json",
			"X-WorkSight-Signature": sig_header,
		},
	)
	print(f"POST {endpoint} ({payload.get('event')})")
	try:
		with urllib.request.urlopen(req, timeout=20) as resp:
			raw = resp.read().decode("utf-8")
			parsed = json.loads(raw)
			print(json.dumps(parsed, indent=2))
			return parsed
	except urllib.error.HTTPError as exc:
		err_body = exc.read().decode("utf-8", errors="replace")
		raise SystemExit(f"HTTP {exc.code} from {endpoint}: {err_body}") from exc


def main() -> None:
	today = datetime.now().strftime("%Y-%m-%d")
	parser = argparse.ArgumentParser(description="Simulate signed WorkSight v1 webhooks locally.")
	parser.add_argument("--base-url", default="http://localhost:8000", help="ERPNext base URL")
	parser.add_argument("--employee-code", default="WS-DUMMY-101", help="Employee attendance_device_id")
	parser.add_argument("--webhook-secret", default="worksight-local-test-secret", help="Webhook HMAC secret")
	parser.add_argument("--arrive-time", default=f"{today}T09:45:00+05:30", help="ISO timestamp for arrival")
	parser.add_argument("--leave-time", default=f"{today}T19:00:00+05:30", help="ISO timestamp for departure")
	parser.add_argument("--ping-only", action="store_true", help="Send webhook.test ping only")
	args = parser.parse_args()

	stamp = int(time.time() * 1000)
	if args.ping_only:
		send_signed_webhook(
			args.base_url,
			args.webhook_secret,
			{
				"id": f"evt-test-{stamp}",
				"event": "webhook.test",
				"createdAt": datetime.now().astimezone().isoformat(),
			},
		)
		return

	print(f"\n--- 1. Simulating employee.arrived (IN) for {args.employee_code} ---")
	send_signed_webhook(
		args.base_url,
		args.webhook_secret,
		{
			"id": f"evt-local-in-{stamp}",
			"event": "employee.arrived",
			"createdAt": args.arrive_time,
			"data": {
				"employeeCode": args.employee_code,
				"at": args.arrive_time,
				"device_id": "CAM-LOCAL-01",
				"location": "Main Gate",
				"confidence": 0.99,
			},
		},
	)

	print(f"\n--- 2. Simulating employee.went_away (OUT) for {args.employee_code} ---")
	send_signed_webhook(
		args.base_url,
		args.webhook_secret,
		{
			"id": f"evt-local-out-{stamp}",
			"event": "employee.went_away",
			"createdAt": args.leave_time,
			"data": {
				"employeeCode": args.employee_code,
				"at": args.leave_time,
				"device_id": "CAM-LOCAL-01",
				"location": "Main Gate",
				"confidence": 0.98,
			},
		},
	)

	base = args.base_url.rstrip("/")
	print(f"\nCheck results at: {base}/desk/worksight-checkin-log and {base}/desk/employee-checkin")


if __name__ == "__main__":
	main()
