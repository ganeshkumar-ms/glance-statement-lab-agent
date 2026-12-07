import base64
import json
import os
import re
import tempfile
import uuid
from email.parser import BytesParser
from email.policy import default as default_email_policy
from pathlib import Path
from urllib.parse import quote, unquote

import boto3
from botocore.config import Config
from services import glance_service, document_service, file_validation, viewer_service

TMP_UPLOADS = Path(tempfile.gettempdir()) / 'uploads'
TMP_UPLOADS.mkdir(parents=True, exist_ok=True)
S3_BUCKET = os.environ.get('GLANCE_S3_BUCKET', 'glance-ui-984625844016')
REGION = os.environ.get('AWS_DEFAULT_REGION', 'us-east-1')

s3_client = boto3.client(
    's3',
    region_name=REGION,
    endpoint_url=f'https://s3.{REGION}.amazonaws.com',
    config=Config(signature_version='s3v4', s3={'addressing_style': 'virtual'}),
)

CORS_HEADERS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'GET, POST, PUT, DELETE, OPTIONS',
    'Access-Control-Allow-Headers': '*',
    'X-Content-Type-Options': 'nosniff',
    'Referrer-Policy': 'no-referrer',
}


import uuid as _uuid

_CURRENT_TRACE_ID = ''


def _init_request_trace(event: dict, context) -> str:
    global _CURRENT_TRACE_ID
    from datetime import datetime, timezone
    hdrs = {str(k).lower(): str(v) for k, v in ((event or {}).get('headers') or {}).items()}
    incoming = (hdrs.get('x-trace-id') or '').strip()
    aws_id = str(getattr(context, 'aws_request_id', '') or '').strip().replace('-', '')
    suffix = (aws_id[:6] if aws_id else _uuid.uuid4().hex[:6]).upper()
    _CURRENT_TRACE_ID = incoming or f"GLN-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{suffix}"
    return _CURRENT_TRACE_ID


def _json_response(status_code: int, payload: dict) -> dict:
    body_obj = dict(payload) if isinstance(payload, dict) else payload
    trace_id = (body_obj.get('trace_id') if isinstance(body_obj, dict) else None) or _CURRENT_TRACE_ID or _uuid.uuid4().hex[:12].upper()
    if isinstance(body_obj, dict) and not body_obj.get('trace_id'):
        body_obj['trace_id'] = trace_id
    print(f"[TRACE] trace_id={trace_id} status={status_code}")
    return {
        'statusCode': status_code,
        'headers': {
            **CORS_HEADERS,
            'Access-Control-Expose-Headers': 'X-Trace-Id',
            'X-Trace-Id': str(trace_id),
            'Content-Type': 'application/json',
        },
        'body': json.dumps(body_obj),
    }


def _parse_multipart(body_bytes: bytes, content_type: str) -> dict:
    raw_msg = b'Content-Type: ' + content_type.encode('utf-8') + b'\r\nMIME-Version: 1.0\r\n\r\n' + body_bytes
    msg = BytesParser(policy=default_email_policy).parsebytes(raw_msg)
    fields = {}
    file_info = None
    if msg.is_multipart():
        for part in msg.iter_parts():
            cd = part.get('Content-Disposition', '')
            if not cd:
                continue
            name = part.get_param('name', header='content-disposition')
            filename = part.get_filename()
            payload = part.get_payload(decode=True) or b''
            if filename:
                file_info = {'filename': filename, 'bytes': payload}
            elif name:
                fields[name] = payload.decode('utf-8', errors='replace')
    return {'fields': fields, 'file': file_info}


def _display_name(stored: str) -> str:
    return stored.split('_', 1)[1] if (len(stored) > 33 and stored[32] == '_') or (len(stored) > 9 and stored[8] == '_') else stored


def _sanitize_filename(filename: str) -> str:
    name = Path(filename or 'document').name
    return re.sub(r'[^\w.\- ()+\[\]]', '_', name) or 'document'


def _get_s3_size(s3_key: str) -> int:
    try:
        head = s3_client.head_object(Bucket=S3_BUCKET, Key=s3_key)
        return int(head.get('ContentLength', 0))
    except Exception:
        return -1


def _resolve_upload(filename: str):
    safe = Path(unquote(filename)).name
    local_path = TMP_UPLOADS / safe
    if not local_path.exists():
        try:
            obj = s3_client.get_object(Bucket=S3_BUCKET, Key=f'uploads/{safe}')
            local_path.write_bytes(obj['Body'].read())
        except Exception:
            return None
    return local_path


try:
    from services.enterprise_security import enforce_payload_and_ip_guard, install_bedrock_guardrail_hook
    install_bedrock_guardrail_hook()
except Exception:
    enforce_payload_and_ip_guard = None


def lambda_handler(event, context):
    _init_request_trace(event, context)
    method = (
        event.get('requestContext', {}).get('http', {}).get('method')
        or event.get('httpMethod')
        or 'GET'
    ).upper()

    raw_path = (
        event.get('requestContext', {}).get('http', {}).get('path')
        or event.get('rawPath')
        or event.get('path')
        or '/'
    )

    if method == 'OPTIONS':
        return {'statusCode': 204, 'headers': CORS_HEADERS, 'body': ''}

    if method == 'POST' and enforce_payload_and_ip_guard is not None:
        _src_ip = (event.get('requestContext') or {}).get('http', {}).get('sourceIp') or 'unknown'
        _raw_len = len(event.get('body') or '')
        _hdrs = {str(k).lower(): str(v).lower() for k, v in (event.get('headers') or {}).items()}
        _raw_body = event.get('body') or ''
        _is_file_req = (
            'multipart/form-data' in _hdrs.get('content-type', '')
            or bool(event.get('isBase64Encoded'))
            or any(k in _raw_body for k in ('"file_content_base64"', '"file_content_b64"', '"image_b64"', '"file_b64"', '"files"', '"documents"', '"content_base64"', '"extracted_text"', '"s3_key"', '"data:image/', '"content_b64"', '"file_name"', '"file"'))
        )
        _max_chars = 25_000_000 if _is_file_req else 60_000
        _ip_guard_rej = enforce_payload_and_ip_guard(_src_ip, _raw_len, max_chars=_max_chars)
        if _ip_guard_rej:
            return _json_response(_ip_guard_rej.get('status_code', 429), {
                'type': 'chat',
                'rejected': True,
                'message': _ip_guard_rej['message'],
                'guardrails': {'status': 'BLOCKED', 'triggered_rule': _ip_guard_rej['reason']},
            })

    # Health check
    if raw_path in ('/api/health', '/health'):
        return _json_response(200, {
            'status': 'ok',
            'agent': 'GLANCE',
            'eyebrow': 'INTERACTIVE STATEMENT LAB',
            'service': 'Enterprise Interactive Statement Lab & Visual Clarity Engine',
        })

    # Document view / download
    if raw_path.startswith('/api/document/') and method == 'GET':
        tail = raw_path[len('/api/document/'):]
        is_view = tail.endswith('/view')
        fname = tail[:-len('/view')] if is_view else tail
        safe_stored = Path(unquote(fname)).name
        disp = _display_name(safe_stored)
        s3_size = _get_s3_size(f'uploads/{safe_stored}')

        if s3_size > 4_000_000 and (not is_view or safe_stored.lower().endswith('.pdf')):
            params = {
                'Bucket': S3_BUCKET,
                'Key': f'uploads/{safe_stored}',
                'ResponseContentDisposition': f'{"inline" if is_view else "attachment"}; filename="{disp}"',
            }
            if is_view and safe_stored.lower().endswith('.pdf'):
                params['ResponseContentType'] = 'application/pdf'
            presigned = s3_client.generate_presigned_url(
                ClientMethod='get_object',
                Params=params,
                ExpiresIn=300,
            )
            return {'statusCode': 302, 'headers': {**CORS_HEADERS, 'Location': presigned}, 'body': ''}

        file_path = _resolve_upload(fname)
        if not file_path or not file_path.exists():
            return _json_response(404, {'detail': 'File not found. Please upload it again.'})

        if is_view:
            if file_path.suffix.lower() == '.pdf':
                return {
                    'statusCode': 200,
                    'headers': {
                        **CORS_HEADERS,
                        'Content-Type': 'application/pdf',
                        'Content-Disposition': f'inline; filename="{disp}"',
                    },
                    'isBase64Encoded': True,
                    'body': base64.b64encode(file_path.read_bytes()).decode('ascii'),
                }
            html_out = viewer_service.render_html(file_path, disp)
            return {
                'statusCode': 200,
                'headers': {**CORS_HEADERS, 'Content-Type': 'text/html; charset=utf-8', 'Content-Security-Policy': 'sandbox'},
                'body': html_out,
            }

        return {
            'statusCode': 200,
            'headers': {
                **CORS_HEADERS,
                'Content-Type': 'application/octet-stream',
                'Content-Disposition': f'attachment; filename="{disp}"',
            },
            'isBase64Encoded': True,
            'body': base64.b64encode(file_path.read_bytes()).decode('ascii'),
        }

    # Statement analysis / chat endpoint
    if raw_path in ('/api/analyze', '/api/statement', '/api/message') and method == 'POST':
        headers = {k.lower(): v for k, v in (event.get('headers') or {}).items()}
        ct = headers.get('content-type', '')
        body_raw = event.get('body') or ''
        body_bytes = base64.b64decode(body_raw) if event.get('isBase64Encoded') else body_raw.encode('utf-8')

        text = ''
        conversation_history = '[]'
        file_name = ''
        doc_meta = None

        if 'multipart/form-data' in ct:
            parsed = _parse_multipart(body_bytes, ct)
            text = parsed['fields'].get('text', '')
            conversation_history = parsed['fields'].get('conversation_history', '[]')
            file_item = parsed['file']
            if file_item and file_item.get('filename'):
                orig_filename = _sanitize_filename(file_item['filename'])
                raw_file_bytes = file_item.get('bytes') or b''
                pre_rej = file_validation.validate_file_pre_extract(orig_filename, raw_file_bytes)
                if pre_rej:
                    return _json_response(200, {
                        'type': 'chat',
                        'message': pre_rej['message'],
                        'rejected': True,
                        'rejection_details': pre_rej,
                        'document': {'filename': orig_filename, 'size': len(raw_file_bytes)},
                    })
                file_name = orig_filename
                storage_id = f"{uuid.uuid4().hex}_{orig_filename}"
                local_file = TMP_UPLOADS / storage_id
                local_file.write_bytes(file_item['bytes'])

                try:
                    s3_client.put_object(
                        Bucket=S3_BUCKET,
                        Key=f'uploads/{storage_id}',
                        Body=file_item['bytes'],
                    )
                except Exception as s3_err:
                    print(f'S3 upload warning: {s3_err}')

                extracted = document_service.extract_document(orig_filename, raw_file_bytes)
                file_text = extracted.get('text', '')
                post_rej = file_validation.validate_file_post_extract(orig_filename, raw_file_bytes, file_text, meta=extracted.get('metadata'))
                if post_rej:
                    return _json_response(200, {
                        'type': 'chat',
                        'message': post_rej['message'],
                        'rejected': True,
                        'rejection_details': post_rej,
                        'document': {'filename': orig_filename, 'size': len(raw_file_bytes)},
                    })
                if text:
                    text = f"{text}\n\n[ATTACHED STATEMENT: {orig_filename}]\n{file_text}"
                else:
                    text = file_text

                doc_meta = {
                    'id': storage_id,
                    'filename': orig_filename,
                    'size': len(file_item['bytes']),
                    'content_type': extracted.get('detected_type', 'application/octet-stream'),
                    'url': f"/api/document/{quote(storage_id)}",
                    'view_url': f"/api/document/{quote(storage_id)}/view",
                    'words': extracted.get('words', 0),
                    'pages': extracted.get('pages', 1),
                    'reading_time': extracted.get('reading_time', '1 min read'),
                    'extraction_status': extracted.get('extraction_status', 'SUCCESS'),
                    'extraction_detail': extracted.get('extraction_detail', 'Content extraction successful'),
                    'preview': extracted.get('preview', ''),
                }
        elif 'application/json' in ct:
            try:
                body_json = json.loads(body_bytes.decode('utf-8'))
                text = body_json.get('text', '')
                conversation_history = json.dumps(body_json.get('conversation_history', []))
            except Exception:
                pass
        else:
            text = body_bytes.decode('utf-8', errors='replace')

        try:
            history = json.loads(conversation_history or '[]')
        except Exception:
            history = []

        clean_content = (text or '').strip()
        if not clean_content:
            return _json_response(200, {
                'type': 'chat',
                'message': "Hello! I'm GLANCE, your Interactive Statement Lab. Share any dense statement or upload a file to get a crystal-clear breakdown.",
            })

        result = glance_service.analyze_statement(
            content=clean_content,
            file_name=file_name,
            conversation_history=history,
            doc_meta=doc_meta,
        )
        if doc_meta:
            result['document'] = doc_meta

        return _json_response(200, result)

    return _json_response(404, {'detail': f'Route {raw_path} not found.'})
