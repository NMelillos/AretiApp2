"""Committed import boundary and timezone-safe history presentation."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import pandas as pd


def commit_statement(db, frame, name, fingerprint, balance, account):
    """Persist a validated statement, history and balance in one transaction."""
    if not str(fingerprint).strip() or not str(name).strip():
        raise ValueError('Statement identity is required.')
    if frame.attrs.get('revolut_sections'):
        return db.save_pending_transactions(frame, name, fingerprint)
    if db.statement_already_imported(fingerprint):
        return 0, True, 0
    if frame.attrs.get('safra_sections'):
        return db.save_pending_transactions(frame, name, fingerprint)
    account, balance = dict(account or {}), dict(balance or {})
    sapphire_account = None
    if frame.attrs.get('sapphire_source'):
        from sapphire_balance_metadata import validate_preview
        sapphire_account = validate_preview(frame, balance, account, db.get_accounts())
        if frame.attrs.get('sapphire_association') and fingerprint != frame.attrs.get('sapphire_document_hash'):
            raise ValueError('Sapphire document identity changed; reload the source.')
    if frame.attrs.get("revolut_source_account"):
        from revolut_account_context import effective_account
        account = effective_account(frame, balance, account)
    if frame.attrs.get('cnb_account'):
        from cnb_import import cnb_account, validate_preview as validate_cnb
        account = cnb_account(frame, db.get_accounts())
        validate_cnb(frame, balance, account)
    if balance.get('source') == 'Russian Revolut Business':
        from revolut_localized import validate_preview as validate_revolut
        validate_revolut(frame, balance, account)
    if balance.get('source') == 'Fifth Third labelled sections':
        from fifth_third_import import validate_preview as validate_fifth
        validate_fifth(frame, balance, account)
    if balance.get('source') == 'BOC bank columns':
        from boc_import import validate_preview
        validate_preview(frame, balance, account)
    if balance.get('source') == 'Citi credit adjustment summary':
        from citi_refund import validate_adjustment_preview
        validate_adjustment_preview(frame, balance, account)
    if not account.get('account_number') or not account.get('currency'):
        raise ValueError('A complete statement account is required.')
    if frame.empty:
        required = ('period_start', 'period_end', 'opening_balance', 'closing_balance')
        if any(balance.get(k) in (None, '') for k in required):
            raise ValueError('An empty statement requires its period and opening/closing balances.')
        try:
            opening = Decimal(str(balance['opening_balance']))
            closing = Decimal(str(balance['closing_balance']))
            if not opening.is_finite() or not closing.is_finite() or opening != closing:
                raise ValueError('An empty statement must have equal finite opening/closing balances.')
            for key in ('money_in', 'money_out'):
                if balance.get(key) not in (None, ''):
                    flow = Decimal(str(balance[key]))
                    if not flow.is_finite() or flow != 0:
                        raise ValueError('Statement activity requires transaction rows.')
        except InvalidOperation:
            raise ValueError('Invalid statement balance.') from None
    elif not {'Date', 'Description', 'Amount', 'currency', 'account_number'}.issubset(frame.columns):
        raise ValueError('The statement preview is incomplete.')
    else:
        for row in frame.to_dict('records'):
            if any(pd.isna(row[key]) or not str(row[key]).strip()
                   for key in ('Date', 'currency', 'account_number')):
                raise ValueError('Transaction date and account identity are required.')
            try:
                amount = Decimal(str(row['Amount']))
            except InvalidOperation:
                raise ValueError('Invalid transaction amount.') from None
            if not amount.is_finite():
                raise ValueError('Invalid transaction amount.')
    conn = db.get_connection()
    try:
        if sapphire_account is not None:
            import json
            cur = conn.cursor()
            if not db.USING_POSTGRES:
                cur.execute('BEGIN IMMEDIATE')
            lock = ' FOR UPDATE' if db.USING_POSTGRES else ''
            cur.execute('SELECT account_name,bank,account_number,currency FROM account_list WHERE id=?'+lock,
                        (sapphire_account['id'],))
            if cur.fetchone()!=tuple(sapphire_account[k] for k in ('account_name','bank','account_number','currency')):
                raise ValueError('Sapphire Setup changed; reload the source.')
            balance['notes'] = json.dumps(dict(action='source-verified Sapphire statement',source_hash=fingerprint,
                source_interest=str(balance['source_interest']),transaction_count=len(frame)))
            if frame.attrs.get('sapphire_association'):
                from sapphire_association import validate
                consent = validate(frame, frame.attrs['sapphire_source'], account, db.get_accounts())
                balance['notes'] += '\n' + json.dumps(dict(action='confirmed Sapphire statement association', **consent))
        if balance.get('source') == 'Citi validated cardholder summary':
            from citi_card_summary import validate
            validate(frame, balance, account, conn)
        result = db.save_pending_transactions(frame, name, fingerprint, _connection=conn)
        inserted, duplicate, skipped = result
        if duplicate:
            conn.rollback()
            return result
        if not frame.empty and not inserted:
            if balance.get('source') != 'BOC bank columns' or skipped != len(frame):
                conn.rollback()
                return 0, True, skipped
            from balance_only import audit_overlap
            balance['notes'] = audit_overlap(conn, frame, balance, account)
        if not db.save_statement_balance(fingerprint, name, balance, account, _connection=conn):
            raise ValueError('The statement balance section could not be recorded.')
        timestamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        cur = conn.cursor()
        cur.execute('UPDATE statement_imports SET imported_at = ? WHERE statement_hash = ?',
                    (timestamp, fingerprint))
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def completed_history(db, history):
    """Do not infer success from a filename/hash or an empty import header alone."""
    if history.empty:
        return history
    conn = db.get_connection()
    try:
        from balance_only import verified_record
        balance_only = set()
        cur = conn.cursor()
        cur.execute('''SELECT statement_hash, notes, bank, account_number, currency,
            opening_balance, money_in, money_out, closing_balance,period_start,period_end FROM statement_balances''')
        for row in cur.fetchall():
            if verified_record(conn, *row[1:9]):
                balance_only.add(row[0])
            else:
                from amex_balance_metadata import verified_record as verified_amex
                if verified_amex(conn,*row[1:9],row[0],*row[9:]):balance_only.add(row[0])
        sections = pd.read_sql_query('''
            SELECT b.statement_hash, COUNT(t.id) AS source_rows
            FROM statement_balances b
            LEFT JOIN classified_transactions t ON t.statement_hash = b.statement_hash
                AND t.split_parent_id IS NULL
            GROUP BY b.statement_hash
        ''', conn)
    finally:
        conn.close()
    result = history[history.statement_hash.isin(sections.statement_hash)].copy()
    counts = sections.set_index('statement_hash').source_rows
    result = result[result.transaction_count.eq(result.statement_hash.map(counts))].copy()
    zero = result.transaction_count.eq(0)
    valid_zero = (result.period_start.fillna('').ne('') & result.period_end.fillna('').ne('')
                  & result.account_number.fillna('').ne('') & result.currency.fillna('').ne('')
                  & result.opening_balance.notna() & result.closing_balance.notna()
                  & result.opening_balance.eq(result.closing_balance))
    result = result[~zero | valid_zero | result.statement_hash.isin(balance_only)].copy()
    from import_feedback import display_status
    result['duplicate_status'] = result.apply(lambda row: display_status(row, row['statement_hash'] in balance_only)[0], axis=1)
    return result


def cyprus_time(value):
    """Legacy timezone-less timestamps cannot be safely assumed to be UTC."""
    if value is None or pd.isna(value) or not str(value).strip():
        return ''
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except ValueError:
        return str(value) + ' (timezone unverified)'
    if parsed.tzinfo is None:
        return str(value) + ' (timezone unverified)'
    return parsed.astimezone(ZoneInfo('Europe/Nicosia')).strftime('%Y-%m-%d %H:%M:%S %Z')
