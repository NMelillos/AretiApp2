"""Read-only account snapshot and standalone A4 landscape print document."""
from datetime import date, datetime, timezone
from decimal import localcontext, ROUND_HALF_EVEN
from html import escape
from zoneinfo import ZoneInfo
import re
import json

import pandas as pd
from financial_decimal import optional_decimal, exact_sum, cents
from import_history import cyprus_time

NOTE = ('INTERIM PARTIAL REPORT: current Setup accounts only. Accounts absent from Setup are outside '
        'this report and are not enumerated. This is not a complete reconciled total of all accounts. '
        'One row per account/currency. Latest normally means committed import time; a verified older '
        'BOC/CNB statement cannot displace a newer complete statement. '
        'Newer incomplete imports remain visible; older balances are never substituted. '
        'Transaction Import Date is the latest transaction-bearing history timestamp for the '
        'selected statement when it imported transactions, or the original transaction imports linked '
        'by a source-verified balance-only overlap. A zero-activity statement retains the account '
        'transaction event independently. Balance-only import and update times are never used. '
        'Statement Closing Date is the source statement period end. Balance Import Date is '
        'the selected balance record persistence time, or its later source-bound balance-completion audit. '
        'Generic record updates do not establish a balance import; unresolved current-value timing is —. '
        'General Report Date is the configured transaction reporting cutoff, not an import time. '
        'The report generation time is shown separately. '
        'An older Transaction Import Date, including one before Statement Closing Date, is not '
        'by itself an error: a later statement may add no new transactions. A zero history count '
        'alone does not prove zero source activity. Closing-date freshness remains separate.')
COLUMNS = ('Account number', 'Account name', 'Bank', 'Transaction Import Date',
           'Statement start date', 'Statement end date', 'Opening balance',
           'Closing balance', 'Currency', 'Closing balance converted to USD', 'Status',
           'Verification', 'Applied FX', 'Credits / money in', 'Debits / money out', 'Balance Import Date')

BANK_ALIASES = {'BOC':'BANKOFCYPRUS','CITIBANK':'CITI','CITIBANKCREDITCARD':'CITI',
                'CNB':'CITYNATIONALBANK','AMEX':'AMERICANEXPRESS',
                'JPMORGANCHASE':'CHASE','SAPPHIRECHASE':'CHASE',
                'FIFTHTHIRD(EXCOMERICA)':'COMERICA'}


def _format_applied_fx(value):
    """Display only: at most six decimal places, fixed notation, no padding zeros.

    The original resolved Decimal remains untouched for USD calculations.
    """
    with localcontext() as context:
        context.rounding = ROUND_HALF_EVEN
        text = format(value, '.6f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def _report_bank_equal(left, right):
    # Explicit successor label only: report matching, never stored identity remapping.
    if left == right:
        return True
    legacy = {'COMERICA', 'FIFTHTHIRD(EXCOMERICA)'}
    normalize = lambda value: re.sub(r'[\s.\-/]', '', str(value or '')).upper()
    return normalize(left) in legacy and normalize(right) in legacy


def _sql_compact(field, postgres):
    value = 'COALESCE(' + field + ", '')"
    for token in (' ', '.', '-', '/'):
        value = 'REPLACE(' + value + ", '" + token + "', '')"
    for code in (9, 10, 13):
        value = 'REPLACE(' + value + ', ' + ('CHR' if postgres else 'CHAR') + '(' + str(code) + "), '')"
    return 'UPPER(' + value + ')'


def _sql_bank(field, postgres):
    compact = _sql_compact(field, postgres)
    return '(CASE ' + compact + ''.join(" WHEN '" + key + "' THEN '" + value + "'" for key,value in BANK_ALIASES.items()) + ' ELSE ' + compact + ' END)'


def _sql_number(number, bank, currency, postgres):
    compact = _sql_compact(number, postgres)
    return '(CASE WHEN LOWER(' + bank + ") LIKE '%safra%' THEN REPLACE(" + compact + ", 'CURRENTACCOUNT' || UPPER(" + currency + ") || 'IBAN', '') ELSE " + compact + ' END)'


def snapshot(db):
    """Select completed imports using the existing completed_history contract.

    Full bank/account/currency identities define the account population. Safra's exact IBAN normalization
    mirrors _safra_page_accounts; no currency-only or name-only matching.
    Balance fields retain the existing balance/import selection. The displayed
    transaction date is independently selected from transaction-bearing history.
    Generic selection reads transaction counts. The narrowly scoped Greek wallet
    authority additionally verifies committed source movements before deriving wallets.
    """
    storage_type = (lambda field: f'pg_typeof(b.{field})::text' if db.USING_POSTGRES
                    else f'typeof(b.{field})')
    source_bank = _sql_bank('matched.bank', db.USING_POSTGRES)
    source_number = _sql_number('matched.account_number','matched.bank','matched.currency',db.USING_POSTGRES)
    bank_match = '(' + source_bank + ' = ' + _sql_bank('a.bank', db.USING_POSTGRES) + ' AND ' + source_bank + " <> '')"
    number_match = ('(' + source_number + ' = ' + _sql_number('a.account_number','a.bank','a.currency',db.USING_POSTGRES)
                    + ' AND ' + source_number + " <> '')")
    from natalia_balance_context import report_links
    connection = db.get_connection()
    try:
        links = report_links(connection)
        from bprojects_report_context import report_links as bprojects_links
        currency_links = [(item[0], 'EUR') for item in links] + bprojects_links(connection)
        from natalia_wallet_report import report_links as wallet_report_links
        wallet_links = wallet_report_links(connection)
    finally:
        connection.close()
    currency_sql = 'currency'
    if currency_links:
        # Only a database integer ID enters this expression. Keep the existing
        # SQL execution contract (including literal LIKE '%' expressions) intact.
        currency_sql = "CASE " + ' '.join(
            "WHEN id=" + str(int(account_id)) + " AND COALESCE(currency,'')='' THEN 'EUR'"
            for account_id, _ in currency_links) + " ELSE currency END"
    wallet_ids = ','.join(str(int(item[0])) for item in wallet_links)
    physical = f'SELECT id,account_name,bank,account_number,{currency_sql} AS currency,rate_type FROM account_list'
    wallet_filter = '1=1'
    if wallet_links:
        physical += f' WHERE id NOT IN ({wallet_ids})'
        for account_id,currency in sorted({(item[0],item[1]) for item in wallet_links}):
            # IDs are integers and currencies were validated against EUR/USD.
            physical += (f" UNION ALL SELECT id,account_name,bank,account_number,'{currency}',"
                         f"'{currency}/USD' FROM account_list WHERE id={int(account_id)}")
        keys = ','.join("'"+key+"'" for _,_,key in wallet_links)  # recomputed SHA256 only
        wallet_filter = f'(a.id NOT IN ({wallet_ids}) OR i.statement_hash IN ({keys}))'
    query = f'''
        WITH accounts AS (
            SELECT id, account_name, bank, account_number, currency, rate_type,
                   CASE WHEN LOWER(bank) LIKE '%safra%'
                        THEN REPLACE(UPPER(REPLACE(account_number, ' ', '')),
                             'CURRENTACCOUNT' || UPPER(currency) || '/IBAN', '')
                        ELSE account_number END AS match_number
            FROM ({physical}) physical
        ), candidates AS (
            SELECT a.id AS account_id, a.currency AS account_currency, i.id AS import_id, i.imported_at, i.transaction_count,
                   EXISTS (SELECT 1 FROM classified_transactions matched
                           WHERE matched.statement_hash = i.statement_hash
                             AND matched.split_parent_id IS NULL
                             AND {bank_match}
                             AND UPPER(matched.currency) = UPPER(a.currency)
                             AND {number_match}) AS has_transaction_rows,
                   b.period_start, b.period_end,
                   b.notes, b.source, b.statement_hash AS balance_statement_hash,
                   b.imported_at AS balance_imported_at, b.updated_at AS balance_updated_at,
                   CAST(b.money_in AS TEXT) AS money_in, CAST(b.money_out AS TEXT) AS money_out,
                   CAST(b.opening_balance AS TEXT) AS opening_balance,
                   CAST(b.closing_balance AS TEXT) AS closing_balance,
                   {storage_type('opening_balance')} AS opening_storage_type,
                   {storage_type('closing_balance')} AS closing_storage_type,
                   b.currency AS statement_currency,
                   b.account_number AS statement_account_number,
                   b.bank AS statement_bank, b.account_name AS statement_account_name,
                   (SELECT COUNT(*) FROM classified_transactions t
                    WHERE t.statement_hash = i.statement_hash AND t.split_parent_id IS NULL) AS source_rows
            FROM accounts a
            JOIN statement_imports i ON EXISTS (
                SELECT 1 FROM statement_balances matched
                WHERE matched.statement_hash = i.statement_hash
                  AND {bank_match}
                  AND UPPER(matched.currency) = UPPER(a.currency)
                  AND {number_match}
            ) OR EXISTS (
                SELECT 1 FROM classified_transactions matched
                WHERE matched.statement_hash = i.statement_hash
                  AND {bank_match}
                  AND UPPER(matched.currency) = UPPER(a.currency)
                  AND {number_match}
            )
            LEFT JOIN statement_balances b ON b.statement_hash = i.statement_hash
            WHERE {wallet_filter}
        )
        SELECT a.id AS account_id, a.account_number, a.account_name, a.bank,
               a.currency, a.rate_type, r.import_id, r.imported_at,
               r.has_transaction_rows, r.period_start, r.period_end, r.opening_balance, r.closing_balance,
               r.notes, r.source, r.money_in, r.money_out,
               r.balance_statement_hash, r.balance_imported_at, r.balance_updated_at,
               r.statement_currency, r.statement_account_number, r.transaction_count,
               r.statement_bank, r.statement_account_name,
               r.source_rows, r.opening_storage_type, r.closing_storage_type
        FROM accounts a LEFT JOIN candidates r ON r.account_id = a.id
            AND COALESCE(r.account_currency,'') = COALESCE(a.currency,'')
        ORDER BY a.bank, a.account_name, a.account_number, a.id
    '''
    connection = db.get_connection()
    try:
        rows = pd.read_sql_query(query, connection, coerce_float=False).to_dict('records')
        from balance_only import verified_record
        for row in rows:
            from flexline_balance_metadata import verified_closing_record
            row['_verified_closing_only']=verified_closing_record(connection,row)
            row['_verified_balance_only'] = verified_record(
                connection, row['notes'], row['statement_bank'], row['statement_account_number'],
                row['statement_currency'], row['opening_balance'], row['money_in'],
                row['money_out'], row['closing_balance'])
            if row['_verified_balance_only']:
                row['_linked_transaction_events'] = _referenced_transaction_events(connection, row)
            elif row['source']=='AMEX screen-reader balance metadata':
                from amex_balance_metadata import verified_record as verified_amex
                event=verified_amex(connection,row['notes'],row['statement_bank'],row['statement_account_number'],row['statement_currency'],row['opening_balance'],row['money_in'],row['money_out'],row['closing_balance'],row['balance_statement_hash'],row['period_start'],row['period_end'])
                if event:
                    row['_verified_balance_only']=True;row['_linked_transaction_events']=[event]
    finally:
        connection.close()
    rates = db._load_rate_lookup()  # One batch, using the application's approved lookup.
    result, warnings, eligible = [], [], []
    populations = {}
    for row in rows:
        populations.setdefault(_account_identity(row), []).append(row)
    selected_rows = []
    for population in populations.values():
        aliases = {row['account_id']: (str(row['account_name'] or ''), str(row['rate_type'] or ''))
                   for row in population}
        imported_rows = [row for row in population if pd.notna(row['import_id'])]
        if not imported_rows:
            selected = min(population, key=lambda row: row['account_id'])
        elif all(_verified_time(row['imported_at']) is not None for row in imported_rows):
            selected = max(imported_rows, key=lambda row: (_verified_time(row['imported_at']), row['import_id']))
        else:
            selected = max(imported_rows, key=lambda row: row['import_id'])
            warnings.append(f"{selected['account_number']}: import ordering is unverified; latest import ID selected because a legacy timestamp is missing, invalid or timezone-unverified.")
        # A newly verified older source may be recorded in history, but must not
        # displace a newer complete statement already available for this identity.
        if imported_rows and selected['source'] in ('BOC bank columns', 'CNB Account Summary'):
            def complete_period(row):
                try:
                    start, end = date.fromisoformat(str(row['period_start'])), date.fromisoformat(str(row['period_end']))
                    return end if (start <= end and optional_decimal(row['opening_balance']) is not None
                                   and optional_decimal(row['closing_balance']) is not None
                                   and row['statement_currency'] == row['currency']
                                   and row['transaction_count'] == row['source_rows']
                                   and (row['transaction_count'] != 0 or row['opening_balance'] == row['closing_balance']
                                        or row['_verified_balance_only'])) else None
                except (ValueError, TypeError):
                    return None
            selected_end = complete_period(selected)
            newer = [row for row in imported_rows if complete_period(row) is not None
                     and selected_end is not None and complete_period(row) > selected_end]
            if newer:
                warnings.append(f"{selected['account_number']}: older verified statement recorded in history; a newer complete statement remains displayed.")
                selected = max(newer, key=lambda row: (complete_period(row), row['import_id']))
        # The transaction history event is independent of latest balance selection.
        transaction_rows = [row for row in imported_rows
                            if pd.notna(row['transaction_count']) and row['transaction_count'] > 0
                            and row['has_transaction_rows'] == 1]
        # Older verified BOC/CNB imports may be recorded after the selected
        # statement. Their transaction timestamp must not relabel its balance.
        if (selected['has_transaction_rows'] == 1 and pd.notna(selected['transaction_count'])
            and selected['transaction_count'] > 0):
            transaction_rows = [selected]
        elif selected['_verified_balance_only']:
            transaction_rows = selected['_linked_transaction_events']
            if not transaction_rows:
                warnings.append(f"{selected['account_number']}: Transaction Import Date unavailable: referenced source transactions have incomplete import history; no unrelated event substituted.")
        transaction_date = '—'
        if transaction_rows:
            if all(_verified_time(row['imported_at']) is not None for row in transaction_rows):
                transaction = max(transaction_rows, key=lambda row: (_verified_time(row['imported_at']), row['import_id']))
            else:
                transaction = max(transaction_rows, key=lambda row: row['import_id'])
                warnings.append(f"{selected['account_number']}: transaction import ordering is unverified; latest transaction-bearing import ID selected. No balance timestamp substituted.")
            transaction_date = cyprus_time(transaction['imported_at']) or '—'
        selected = dict(selected)
        selected['_transaction_import_date'] = transaction_date
        if len(aliases) > 1:
            representative = min(population, key=lambda row: row['account_id'])
            selected['_display_number'] = representative['account_number']
            selected['_display_bank'] = representative['bank']
            selected['_ambiguous_aliases'] = [f'{name} ({rate or "rate unspecified"})'
                                              for _, (name, rate) in sorted(aliases.items())]
        selected_rows.append(selected)
    for row in selected_rows:
        ambiguous = row.get('_ambiguous_aliases')
        imported = pd.notna(row['import_id'])
        balance_date, balance_date_reason = _balance_import_date(row)
        if balance_date_reason:
            warnings.append(f"{row['account_number']}: {balance_date_reason}")
        label_mismatch = imported and pd.notna(row['statement_account_name']) and (
            row['statement_account_name'] != row['account_name'] or not _report_bank_equal(row['statement_bank'], row['bank']))
        currency = (row['statement_currency'] if imported and pd.notna(row['statement_currency'])
                    and str(row['statement_currency']).strip() else row['currency']) or ''
        opening = optional_decimal(row['opening_balance']) if imported else None
        closing = optional_decimal(row['closing_balance']) if imported else None
        from sapphire_balance_metadata import report_values
        opening,closing,sapphire_sign=report_values(row,opening,closing)
        closing_only=row.get('_verified_closing_only',False)
        complete = imported and opening is not None and closing is not None and all(
            pd.notna(row[key]) and str(row[key]).strip() for key in ('period_start', 'period_end'))
        complete = complete and pd.notna(row['statement_currency']) and bool(str(row['statement_currency']).strip())
        complete = complete and pd.notna(row['statement_account_number']) and bool(str(row['statement_account_number']).strip())
        def identity_number(value):
            compact = str(value).replace(' ', '').upper()
            return compact.replace('CURRENTACCOUNT' + str(currency).upper() + '/IBAN', '') if 'safra' in str(row['bank']).lower() else str(value)
        complete = complete and str(row['statement_currency']).upper() == str(row['currency']).upper()
        complete = complete and identity_number(row['statement_account_number']) == identity_number(row['account_number'])
        complete = complete and _report_bank_equal(row['statement_bank'], row['bank']) and row['statement_account_name'] == row['account_name']
        complete = complete and row['transaction_count'] == row['source_rows']
        if complete:
            try:
                complete = date.fromisoformat(str(row['period_start'])) <= date.fromisoformat(str(row['period_end']))
            except ValueError:
                complete = False
        if complete and row['transaction_count'] == 0 and opening != closing and not row['_verified_balance_only']:
            complete = False
        precision_known = currency.upper() in ('USD', 'EUR', 'GBP', 'CHF')
        exact_storage = all(str(row[key]).lower() in ('numeric', 'decimal', 'text', 'integer', 'bigint', 'smallint')
                            for key in ('opening_storage_type', 'closing_storage_type'))
        exact_precision = exact_storage and precision_known and all(value is None or value == cents(value)
                                                  for value in (opening, closing))
        closing_precision=(closing_only and str(row['closing_storage_type']).lower() in ('numeric','decimal','text','integer','bigint','smallint')
                           and closing is not None and closing==cents(closing))
        card_convention = (_account_identity(row)[0] in ('CITI', 'AMERICANEXPRESS', 'CHASE')
                           or any(token in (str(row['bank']) + ' ' + str(row['account_name'])).lower()
                                  for token in ('credit card', 'liability')))
        verification = ('AMBIGUOUS SETUP IDENTITY' if ambiguous else 'NO IMPORT' if not imported else 'SETUP/SOURCE LABEL MISMATCH' if label_mismatch else 'VERIFIED CLOSING METADATA ONLY' if closing_precision else 'INCOMPLETE METADATA' if not complete
                        else 'UNVERIFIED BINARY STORAGE' if not exact_storage
                        else 'UNVERIFIED STORED PRECISION' if not exact_precision
                        else 'LIABILITY CONVENTION UNVERIFIED' if card_convention
                        else 'SOURCE RECONCILIATION NOT VERIFIED')
        usd = None
        applied_fx = ''
        if ((complete and exact_precision) or closing_precision) and not ambiguous and not label_mismatch:
            if currency.upper() == 'USD':
                usd = closing
                applied_fx = '1 (USD identity)'
            elif pd.notna(pd.to_datetime(row['period_end'], errors='coerce')):
                _, rate = db._resolve_rate_for_values(
                    rates, row['rate_type'], currency, row['period_end'])
                if (parsed_rate := optional_decimal(rate)) is not None and parsed_rate > 0:
                    usd = db._usd_from_amount(closing, parsed_rate)
                    applied_fx = f'{_format_applied_fx(parsed_rate)} (Setup rate at statement month)'
        if ambiguous:
            warnings.append(f"{row['account_number']}: AMBIGUOUS SETUP IDENTITY; aliases: {'; '.join(ambiguous)}. One account/currency row is shown using the latest available import; excluded from total until Setup ownership is resolved.")
        elif label_mismatch:
            warnings.append(f"{row['account_number']}: SETUP/SOURCE LABEL MISMATCH. Latest stored balances remain visible; source labels: {row['statement_bank']} / {row['statement_account_name']}. Excluded from total until ownership/labels are verified.")
        elif imported and usd is None:
            warnings.append(f"{row['account_number']}: USD NOT AVAILABLE ({verification}); excluded from total.")
        elif not imported:
            warnings.append(f"{row['account_number']}: NO IMPORT; excluded from total.")
        elif closing_only:
            warnings.append(f"{row['account_number']}: verified closing-only USD liability; opening/activity/period start remain unknown. Included only in Debts using its source-verified closing value.")
        elif sapphire_sign:
            warnings.append(f"{row['account_number']}: printed Sapphire liability balances are sign-converted for presentation only; stored balances and transaction signs remain unchanged.")
        elif card_convention:
            from balance_report_sections import section
            is_debt=section({'Bank':row.get('_display_bank',row['bank']),'Account number':row.get('_display_number',row['account_number'])})=='Debts'
            warnings.append(f"{row['account_number']}: card/liability USD equivalent retains the stored statement sign; " + ('included only in the separate Debts total, never netted against Deposits.' if is_debt else 'excluded from total pending an approved net-value convention.'))
        if usd is not None and not card_convention and not closing_only:
            eligible.append(usd)
        credits = optional_decimal(row['money_in']) if imported else None
        debits = optional_decimal(row['money_out']) if imported else None
        from sapphire_balance_metadata import report_activity
        credits, debits = report_activity(row, credits, debits)
        result.append(dict(zip(COLUMNS, (
            row.get('_display_number', row['account_number']) or '', '; '.join(ambiguous) if ambiguous else (str(row['account_name']) + '; source label: ' + str(row['statement_account_name']) if label_mismatch else row['account_name'] or ''), row.get('_display_bank', row['bank']) or '',
            row['_transaction_import_date'],
            row['period_start'] if imported and pd.notna(row['period_start']) else '',
            row['period_end'] if imported and pd.notna(row['period_end']) else '',
            opening, closing,
            currency, usd if usd is not None else ('NOT AVAILABLE' if imported else ''),
            'AMBIGUOUS SETUP IDENTITY' if ambiguous else ('CLOSING ONLY' if closing_precision else 'IMPORTED' if complete else 'INCOMPLETE') if imported else 'NO IMPORT',
            verification, applied_fx, credits, debits,
            balance_date,
        ))))
        result[-1]['_balance_import_order'] = cyprus_time(row['imported_at']) if imported else ''
    # Preserve existing balance-order semantics despite the independent display date.
    result.sort(key=lambda row: (row['Bank'], row['Account name'],
                                -(datetime.fromisoformat(row['_balance_import_order'][:19]).timestamp()
                                  if _iso_time(row['_balance_import_order']) else 0), row['Account number']))
    for row in result:
        row.pop('_balance_import_order')
    from balance_report_sections import totals
    return result, totals(result)['Deposits'], warnings


def _account_identity(row):
    bank = re.sub(r'[\s.\-/]', '', str(row['bank'] or '')).upper()
    bank = BANK_ALIASES.get(bank, bank)
    currency = str(row['currency'] or '').strip().upper()
    number = str(row['account_number'] or '').strip().upper()
    if 'SAFRA' in bank:
        number = re.sub(r'\s', '', number)
        number = number.replace('CURRENTACCOUNT' + currency + '/IBAN', '')
    number = re.sub(r'[\s.\-/]', '', number)
    # Missing identifiers cannot establish equality between unrelated Setup rows.
    return (bank, number, currency) if bank and number and currency else ('UNRESOLVED', row['account_id'])


def _verified_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _referenced_transaction_events(connection, row):
    """Only already-verified source references may supply overlap import dates."""
    from balance_only import PREFIX
    refs = json.loads(row['notes'][len(PREFIX):])['references']
    ids = [ref[0] for ref in refs]
    placeholders = ','.join('?' for _ in ids)
    cursor = connection.cursor()
    try:
        cursor.execute(f'''SELECT i.id, i.imported_at, i.transaction_count, COUNT(*)
            FROM classified_transactions t
            LEFT JOIN statement_imports i ON i.statement_hash = t.statement_hash
            WHERE t.id IN ({placeholders}) AND t.bank = ? AND t.account_number = ?
              AND t.currency = ? AND t.split_parent_id IS NULL
            GROUP BY i.id, i.imported_at, i.transaction_count''',
            (*ids, row['statement_bank'], row['statement_account_number'], row['statement_currency']))
        events = cursor.fetchall()
    finally:
        cursor.close()
    if sum(event[3] for event in events) != len(ids) or any(event[0] is None or event[2] is None or event[2] <= 0 for event in events):
        return []
    return [dict(import_id=event[0], imported_at=event[1]) for event in events]


def _balance_import_date(row):
    """Report-only provenance; never borrow transaction or generic edit time."""
    if not pd.notna(row.get('balance_statement_hash')):
        return '—', ''
    first = row.get('balance_imported_at')
    updated = row.get('balance_updated_at')
    first_time, updated_time = _verified_time(first), _verified_time(updated)
    events = []
    audit_action = {'BOC bank columns':'user-confirmed BOC balances only',
                    'Russian Revolut Business':'user-confirmed Revolut balances only',
                    'English Revolut Completed Source':'user-confirmed English Revolut balances only',
                    'CNB Account Summary':'user-confirmed CNB balances only',
                    'AMEX screen-reader balance metadata':'user-confirmed AMEX PDF balances only',
                    'Sapphire Chase source liability summary':'source-verified Sapphire balances only'}.get(row.get('source'))
    if audit_action:
        for line in str(row.get('notes') or '').splitlines():
            try:
                event = json.loads(line)
                if (not isinstance(event, dict)
                    or event.get('action') != audit_action
                    or event.get('source_hash') != row['balance_statement_hash']
                    or not event.get('actor') or event.get('transaction_changes') != 0):
                    continue
                stamp = _verified_time(event.get('confirmed_at'))
                if (stamp is not None and (first_time is None or stamp >= first_time)
                    and updated_time is not None and stamp == updated_time):
                    events.append(stamp)
            except (ValueError, TypeError):
                continue
    if events:
        return cyprus_time(max(events).isoformat()), ''
    # updated_at is also written by account-label and manual metadata editors.
    # It cannot safely be presented as an import event or silently ignored.
    if (pd.notna(updated) and str(updated).strip()
        and str(updated) != str(first)
        and not (first_time is not None and updated_time == first_time)):
        return '—', 'Balance Import Date unavailable: later metadata update has no matching source-bound balance event; no transaction/update timestamp substituted.'
    try:
        datetime.fromisoformat(str(first).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return '—', 'Balance Import Date unavailable: balance persistence timestamp is missing or invalid.'
    return cyprus_time(first), ''


def _iso_time(value):
    try:
        datetime.fromisoformat(str(value)[:19])
        return bool(value)
    except ValueError:
        return False


def fresh_closing(value, generated_at):
    """Closing-date calendar age in Cyprus; unknown/future dates fail closed."""
    try:
        closed = date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return False
    today = generated_at.astimezone(ZoneInfo('Europe/Nicosia')).date()
    return 0 <= (today - closed).days <= 30


def fresh_import(value, generated_at):
    """Compatibility helper: import timestamps no longer determine freshness."""
    return False


def workbook_bytes(rows, total, warnings, generated_at=None):
    """Same authoritative dataset; Excel precision limits are explicit."""
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font
    generated_at = generated_at or datetime.now(ZoneInfo('Europe/Nicosia'))
    book = Workbook()
    sheet = book.active
    sheet.title = 'Latest Import Balances'
    sheet.append(list(COLUMNS))
    for row in rows:
        values = []
        for column in COLUMNS:
            value = row[column]
            if hasattr(value, 'as_tuple'):
                # Numeric Excel cells are safe only within its 15-digit contract.
                value = float(value) if len(value.as_tuple().digits) <= 15 else str(value)
            values.append(value)
        sheet.append(values)
        sheet.cell(sheet.max_row, COLUMNS.index('Transaction Import Date')+1).font = Font(color='000000')
        sheet.cell(sheet.max_row, COLUMNS.index('Balance Import Date')+1).font = Font(color='000000')
        sheet.cell(sheet.max_row, COLUMNS.index('Statement end date')+1).font = Font(color='146B36' if fresh_closing(row['Statement end date'], generated_at) else 'B42318')
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = 's'
        for position in (7,8,10,COLUMNS.index('Credits / money in')+1,COLUMNS.index('Debits / money out')+1):
            known_precision = position == 10 or row['Currency'].upper() in ('USD','EUR','GBP','CHF')
            sheet.cell(sheet.max_row, position).number_format = (
                '#,##0.00;[Red]-#,##0.00' if known_precision else '#,##0.################')
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = sheet.dimensions
    info = book.create_sheet('Verification')
    info.append(['Generated', (generated_at or datetime.now(ZoneInfo('Europe/Nicosia'))).isoformat()])
    info.append(['Report scope', NOTE])
    info.append(['Total basis', 'Eligible deposit balances only; liabilities and unverified values excluded'])
    info.append(['Partial USD total (current Setup eligible deposits)', float(total) if len(total.as_tuple().digits) <= 15 else str(total)])
    info.cell(4,2).number_format = '#,##0.00'
    info.append(['Excel precision', 'Values exceeding 15 digits are exact text, not rounded numeric cells.'])
    info.append(['Excluded accounts/balances', 'Per-account exclusions and reasons follow; balances remain visible on the main sheet. Accounts outside Setup are not enumerated.'])
    if not warnings:
        info.append(['Excluded', 'No current Setup balances excluded by report eligibility; accounts outside Setup remain outside scope.'])
    for warning in warnings:
        info.append(['Excluded' if 'excluded' in warning.lower() else 'Verification warning', warning])
    for row in info:
        for cell in row:
            if isinstance(cell.value, str):
                cell.data_type = 's'
    # Keep the established complete ledger and its columns intact; provide the
    # two requested sections as explicit worksheets from the identical rows.
    from balance_report_sections import partition,totals,eligible,grand_total
    from copy import copy
    amounts=totals(rows)
    for name,group in partition(rows).items():
        section_sheet=book.create_sheet(name);section_sheet.append(list(COLUMNS))
        for item in group:
            original=rows.index(item)+2
            section_sheet.append([sheet.cell(original,c).value for c in range(1,len(COLUMNS)+1)])
            for column in range(1,len(COLUMNS)+1):
                target=section_sheet.cell(section_sheet.max_row,column);source=sheet.cell(original,column)
                target.font=copy(source.font);target.number_format=source.number_format;target.data_type=source.data_type
        total_row=['']*len(COLUMNS);total_row[0]=name+' USD Total';total_row[9]=str(amounts[name]);section_sheet.append(total_row)
        from openpyxl.styles import Alignment
        section_sheet.merge_cells(start_row=section_sheet.max_row,start_column=1,end_row=section_sheet.max_row,end_column=9)
        section_sheet.cell(section_sheet.max_row,1).alignment=Alignment(horizontal='right')
        section_sheet.freeze_panes='A2'
        section_sheet.append(['Scope',NOTE])
        section_sheet.append(['Total basis','Eligible signed USD equivalents; Grand Total adds the two section totals once.'])
        for item in group:
            if not eligible(item,name):section_sheet.append(['Excluded',str(item['Account number'])+': '+str(item['Verification'])])
    summary=book.create_sheet('USD Totals');summary.append(['Section','Signed USD equivalent'])
    for name,value in amounts.items():summary.append([name,str(value)])
    grand=grand_total(rows)
    summary.append(['Grand Total','NOT AVAILABLE' if grand is None else str(grand)])
    if grand is None:summary.append(['Reason','Current Setup USD coverage is incomplete; partial section sums are not a final total.'])
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def print_document(rows, total, warnings, generated_at=None):
    generated_at = generated_at or datetime.now(ZoneInfo('Europe/Nicosia'))
    def cell(value, currency='USD'):
        if value is None:
            return ''
        # Display only. Unverified stored precision is explicitly disclosed and
        # excluded from arithmetic; cents never reconstructs historical truth.
        if hasattr(value, 'as_tuple'):
            return escape(format(cents(value), ',.2f') if currency.upper() in ('USD','EUR','GBP','CHF')
                          else format(value, ',f'))
        return escape(str(value))
    headings = ''.join(f'<th>{escape(column)}</th>' for column in COLUMNS)
    body_parts = []
    for row in rows:
        body_parts.append('<tr>' + ''.join(
            f'<td class="status-attention" title="{escape(str(row[column]),quote=True)}">{cell(row[column])}</td>'
            if (column=='Verification' and row[column] in ('NO IMPORT','INCOMPLETE')) or (row['Status'] in ('NO IMPORT','INCOMPLETE') and (column=='Status' or str(row[column])=='NOT AVAILABLE'))
            else f'<td class="{"fresh" if fresh_closing(row[column], generated_at) else "stale"}">{cell(row[column])}</td>'
            if column == 'Statement end date'
            else f'<td title="{escape(str(row[column]),quote=True)}"' + (' style="color:#000000"' if column in ('Transaction Import Date', 'Balance Import Date') else '') + f'>{cell(row[column], row["Currency"] if column in ("Opening balance", "Closing balance", "Credits / money in", "Debits / money out") else "USD")}</td>' for column in COLUMNS) + '</tr>')
    body = ''.join(body_parts)
    from balance_report_sections import partition,totals,grand_total
    amounts=totals(rows);parts={id(row):part for row,part in zip(rows,body_parts)}
    def total_row(label,value):
        return '<tr class="total"><th colspan="9" style="text-align:right">'+label+'</th><td'+(' class="status-attention"' if value is None and any(r['Status'] in ('NO IMPORT','INCOMPLETE') for r in rows) else '')+' style="text-align:right">'+('NOT AVAILABLE' if value is None else cell(value))+'</td><td colspan="6"></td></tr>'
    grand=grand_total(rows)
    sections=''.join('<h2>'+name+'</h2><table><thead><tr>'+headings+'</tr></thead><tbody>'+''.join(parts[id(row)] for row in group)+'</tbody><tfoot>'+total_row(name+' USD Total (PARTIAL TOTAL USD)',amounts[name])+(total_row('Grand Total',grand) if name=='Debts' else '')+('<tr><td colspan="16">Grand Total withheld: current Setup USD coverage is incomplete. Partial section sums are not a final total.</td></tr>' if name=='Debts' and grand is None else '')+'</tfoot></table>' for name,group in partition(rows).items())
    warning_html = ''.join(f'<li>{escape(warning)}</li>' for warning in warnings)
    return f'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Latest Import Balances</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
@page {{ size: A4 landscape; margin: 10mm; }}
* {{ box-sizing: border-box; }}
body {{ margin: 20px; color: #182638; font-family: Arial, sans-serif; font-size: 11px; }}
h1 {{ font-size: 22px; margin: 0 0 8px; }}
p {{ line-height: 1.5; margin: 6px 0; }}
table {{ width: 100%; border-collapse: collapse; margin: 16px 0; table-layout: fixed; }}
th, td {{ padding: 7px 5px; border-bottom: 1px solid #ccd4df; vertical-align: top;
           overflow-wrap: anywhere; text-align: left; }}
th {{ background: #eaf0f6; font-size: 10px; }}
.fresh {{ color: #146b36; font-weight: bold; }}
.stale {{ color: #b42318; font-weight: bold; }}
.status-attention {{ color: #b42318; }}
td:nth-child(7), td:nth-child(8), td:nth-child(10) {{ text-align: right; }}
tr {{ break-inside: avoid; }} thead {{ display: table-header-group; }}
.total {{ font-size: 15px; font-weight: bold; border-top: 2px solid #182638; padding-top: 12px; }}
.warnings {{ color: #803900; }}
button {{ margin: 14px 0; padding: 8px 14px; cursor: pointer; }}
@media print {{ body {{ margin: 0; font-size: 9px; }} button {{ display: none; }}
               th, td {{ padding: 5px 4px; }} th {{ font-size: 9px; }} }}
</style></head><body>
<h1>Latest Import Balances</h1>
<p>As of: {escape(generated_at.strftime('%Y-%m-%d %H:%M:%S %Z'))}</p>
<p>{NOTE}</p>
<p>Status: IMPORTED / INCOMPLETE / NO IMPORT. Closing dates 30 days old or less are green; older, unknown or future closing dates are red. Transaction Import Dates are always black and never use balance-only import/update timestamps.
Legacy timezone uncertainty is preserved. Binary storage and decimal tails are unverified, displayed at currency precision and excluded from totals.
Approved debt accounts are shown separately with their approved liability signs. Deposits and Debts have independent partial USD sums; Grand Total adds those signed USD sums once. Verified closing-only USD liabilities do not imply known opening balances or activity. All other eligibility safeguards remain active.</p>
<p>Non-USD values use Setup &gt; Rates as of each statement end date: the latest configured rate at or before that month,
or the earliest configured rate when no earlier month exists (existing application policy). Missing rates are excluded.</p>
<button onclick="window.print()">Print / Save as PDF</button>
{sections}
<h2>Excluded balances and other verification warnings</h2>
<p>Only warnings stating that a balance is excluded remove it from the partial total.
Import-time verification warnings alone do not change balance eligibility.</p>
{'' if warnings else '<p>No current Setup balances excluded by report eligibility; accounts outside Setup remain outside scope.</p>'}
<ul class="warnings">{warning_html}</ul>
</body></html>'''


def align_balance_tables(document):
    """Presentation only: identical content-sized columns across both sections."""
    from html.parser import HTMLParser
    class Cells(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True);self.tables=[];self.table=None;self.row=[];self.cell=None
        def handle_starttag(self,tag,attrs):
            if tag=='table':self.table=[]
            elif tag=='tr':self.row=[]
            elif tag in ('th','td'):
                self.cell=[];self.span=int(dict(attrs).get('colspan','1'))
            elif tag=='br' and self.cell is not None:self.cell.append('\n')
        def handle_data(self,data):
            if self.cell is not None:self.cell.append(data)
        def handle_endtag(self,tag):
            if tag in ('th','td') and self.cell is not None:
                self.row.append((''.join(self.cell),self.span));self.cell=None
            elif tag=='tr' and self.table is not None and self.row and all(span==1 for _,span in self.row):self.table.append(self.row)
            elif tag=='table' and self.table is not None:self.tables.append(self.table);self.table=None
    parsed=Cells();parsed.feed(document)
    rows=[row for table in parsed.tables for row in table]
    if not rows or len({len(row) for row in rows})!=1:return document
    count=len(rows[0])
    def text_width(line):
        return sum(9.5 if c in 'WM' else 7.2 if c.isupper() else 5.6 if c.isdigit()
                   else 2.8 if c.isspace() else 5.2 for c in line)
    widths=[max(32,int(max(text_width(line) for row in rows for line in row[index][0].split('\n'))+6)) for index in range(count)]
    caps=({0:145,1:145,2:95,10:88,11:145,12:110} if count==16 else {0:95,1:145,2:145} if count==9 else {})
    widths=[min(width,caps.get(i,width)) for i,width in enumerate(widths)]
    columns='<colgroup>'+''.join('<col style="width:'+str(width)+'px">' for width in widths)+'</colgroup>'
    def opening(match):
        tag=match[0];style='table-layout:fixed;width:'+str(sum(widths))+'px'
        if 'style="' in tag:tag=re.sub(r'style="([^"]*)"',lambda s:'style="'+s[1]+';'+style+'"',tag,count=1)
        else:tag=tag[:-1]+' style="'+style+'">'
        return tag+columns
    return re.sub(r'<table\b[^>]*>',opening,document)


def screen_document(document, rows=None):
    """Screen-only density; the downloadable print document is untouched."""
    style='''<style>@media screen {
body.balances-screen { margin:0; font-size:10px; line-height:1.1; background:#fff; }
body.balances-screen td:nth-child(1),body.balances-screen td:nth-child(2),body.balances-screen td:nth-child(3),body.balances-screen td:nth-child(12),body.balances-screen td:nth-child(13),body.balances-screen td:nth-child(14) { overflow:hidden;text-overflow:ellipsis;white-space:nowrap; }
.balances-screen > h1, .balances-screen > p:not(.total),
.balances-screen > button, .balances-screen > .warnings,
.balances-screen > h2:last-of-type { display:none; }
.balances-screen table { width:max-content; max-width:none; table-layout:auto; margin:1px 0; }
.balances-screen th { white-space:normal; max-width:82px; line-height:1.05; background:#f7f8fa; }
.balances-screen td { white-space:nowrap; overflow-wrap:normal; }
.balances-screen th, .balances-screen td { padding:1px 2px; }
.balances-screen h2 { margin:3px 0 1px; font-size:12px; }
.balances-screen .total { margin:2px 0; padding-top:2px; font-size:11px; }
.balances-screen td { text-align:left; }
.balances-screen td:nth-child(8), .balances-screen td:nth-child(9), .balances-screen td:nth-child(11), .balances-screen td:nth-child(15), .balances-screen td:nth-child(16) { text-align:right; }
.balances-screen .grand-summary { position:sticky;left:0;top:0;z-index:1;background:#fff;width:fit-content;max-width:100vw;padding:2px 0;font-weight:bold; }
.balances-screen tfoot td { overflow:visible !important;text-overflow:clip !important; }
}</style>'''
    # Header wrapping must not depend on the width of an unbroken account/date
    # value below it. This screen-only copy retains every cell and download.
    def reorder(match):
        cells=re.findall(r'<t[hd]\b[^>]*>.*?</t[hd]>',match[1],re.DOTALL)
        if len(cells)!=16 or any('colspan=' in cell for cell in cells):return match[0]
        cells.insert(4,cells.pop(15))
        return '<tr>'+''.join(cells)+'</tr>'
    # Screen column move only: retain exact existing values, dates and exports.
    document=re.sub(r'<tr>(.*?)</tr>',reorder,document,flags=re.DOTALL)
    document=document.replace('<th>Balance Import Date</th>','<th>Balances Import Date</th>')
    document=document.replace('colspan="9" style="text-align:right"','colspan="10" style="text-align:right"').replace('<td colspan="6"></td>','<td colspan="5"></td>')
    grand=re.search(r'>Grand Total</th><td[^>]*>(.*?)</td>',document)
    summary=''
    if grand:
        summary='<div class="grand-summary">Grand Total: '+('<span class="status-attention">'+grand[1]+'</span>' if grand[1]=='NOT AVAILABLE' and 'class="status-attention"' in document else grand[1])+(' — current Setup USD coverage is incomplete.' if grand[1]=='NOT AVAILABLE' else ' USD')+'</div>'
    if rows is not None:
        from balance_report_sections import totals, eligible, section
        excluded=[row for row in rows if not eligible(row,section(row))]
        missing=sum(row.get('Status')=='NO IMPORT' for row in excluded)
        other=len(excluded)-missing
        amounts=totals(rows)
        available=exact_sum(amounts.values()) if len(excluded)<len(rows) else None
        value='$'+format(available,',.2f') if available is not None else 'NOT AVAILABLE'
        label='Grand Total (available balances only)'
        note=f'Excludes {missing} accounts with no current imported balance.'
        if other:note+=f' Also excludes {other} accounts without eligible USD balances.'
        summary='<div class="grand-summary">'+label+': '+('<span class="status-attention">'+value+'</span>' if value=='NOT AVAILABLE' and any(row.get('Status') in ('NO IMPORT','INCOMPLETE') for row in excluded) else value)+'<br><span style="font-weight:normal">'+note+'</span></div>'
        document=re.sub(r'>Grand Total</th><td([^>]*)>.*?</td>',lambda match:'>'+label+'</th><td'+(match[1].replace(' class="status-attention"','') if value!='NOT AVAILABLE' else match[1])+'>'+value+'</td>',document)
        document=re.sub(r'<tr><td colspan="16">Grand Total withheld:.*?</td></tr>','',document)
    def heading(match):
        words=match[1].split(' ');split=(len(words)+1)//2
        return '<th>'+' '.join(words[:split])+('<br>'+' '.join(words[split:]) if len(words)>1 else '')+'</th>'
    document=re.sub(r'<th>([^<]+)</th>',heading,document)
    document=align_balance_tables(document.replace('</head>',style+'</head>',1).replace('<body>','<body class="balances-screen">'+summary,1))
    # Use the actual browser font, not character-count estimates. Both sections
    # receive the same widths; financial/date cells are never capped or clipped.
    sizing='''<script>
(()=>{
const tables=[...document.querySelectorAll('table')];
const canvas=document.createElement('canvas'),ctx=canvas.getContext('2d');
if(!ctx||tables.length!==2)return;
const widths=Array(16).fill(0),caps={0:145,1:145,2:95,11:88,12:145,13:110};
for(const table of tables)for(const row of [...table.tHead.rows,...table.tBodies[0].rows]){
 if(row.cells.length!==16)continue;
 [...row.cells].forEach((cell,i)=>{
  const css=getComputedStyle(cell);ctx.font=css.fontWeight+' '+css.fontSize+' '+css.fontFamily;
  const width=Math.max(...cell.innerText.split('\\n').map(s=>ctx.measureText(s).width))+parseFloat(css.paddingLeft)+parseFloat(css.paddingRight)+2;
  widths[i]=Math.max(widths[i],Math.min(width,caps[i]||Infinity));
 });
}
for(const table of tables)for(const row of table.tFoot.rows){
 if(row.cells.length!==3)continue;
 const cell=row.cells[1],css=getComputedStyle(cell);
 ctx.font=css.fontWeight+' '+css.fontSize+' '+css.fontFamily;
 widths[10]=Math.max(widths[10],ctx.measureText(cell.innerText).width+parseFloat(css.paddingLeft)+parseFloat(css.paddingRight)+2);
}
for(const table of tables){
 [...table.querySelectorAll('col')].forEach((col,i)=>col.style.width=Math.ceil(widths[i])+'px');
 table.style.width=widths.reduce((sum,w)=>sum+Math.ceil(w),0)+'px';
}
})();
</script>'''
    return document.replace('</body>',sizing+'</body>',1)


def render(st):
    import db
    import streamlit.components.v1 as components
    st.subheader('Latest Import Balances')
    try:
        rows, total, warnings = snapshot(db)
    except Exception:
        st.error('Latest Import Balances is temporarily unavailable. Please try again.')
        return  # Database errors must not expose connection details in the report.
    st.caption('INTERIM PARTIAL REPORT — current Setup accounts. Deposits and Debts retain separate USD totals.')
    document = print_document(rows, total, warnings)
    with st.expander('Report scope, date guidance and verification details',expanded=False):
        # Relocate every existing explanatory paragraph; do not remove policy
        # text or alter the downloadable print/export representation.
        guidance=''.join(re.findall(r'<p(?![^>]*class="total")[^>]*>.*?</p>',document,re.DOTALL))
        st.markdown(guidance,unsafe_allow_html=True)
        for warning in warnings:st.warning(warning)
    st.caption('Download the printable report and open it in your browser to Print / Save as PDF (A4 landscape).')
    st.download_button('Download printable report', document.encode('utf-8'),
                       file_name='latest_import_balances.html', mime='text/html')
    st.download_button('Download balances workbook', workbook_bytes(rows,total,warnings),
                       file_name='latest_import_balances.xlsx',
                       mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    components.html(screen_document(document, rows), height=min(650,max(110,100+16*len(rows))), scrolling=True)
