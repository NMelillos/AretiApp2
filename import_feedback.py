"""Read-only import presentation; never control or alter persistence."""
from decimal import Decimal
from pathlib import Path
import pandas as pd


def display_status(row, balance_only=False):
    """Classify an already committed history row, preserving CSV semantics."""
    if balance_only:
        return 'Balance-only', 'success'
    try:
        count=int(row.get('transaction_count'))
    except (ValueError,TypeError,OverflowError):
        return 'Incomplete / unverified import', 'warning'
    if count>0 and Path(str(row.get('statement_name') or '')).suffix.lower() in ('.csv','.xlsx','.xls'):
        return 'Imported','success'
    required=('period_start','period_end','account_number','currency','opening_balance','closing_balance','money_in','money_out')
    if count<0 or any(row.get(k) is None or pd.isna(row.get(k)) or not str(row.get(k)).strip() for k in required):
        return 'Incomplete / missing balances','warning'
    try:
        if any(not Decimal(str(row[k])).is_finite() for k in ('opening_balance','closing_balance','money_in','money_out')):
            return 'Incomplete / missing balances','warning'
    except (ValueError,TypeError,ArithmeticError):
        return 'Incomplete / missing balances','warning'
    if row.get('reconciliation_status')!='OK':
        return 'Imported with balance warning','warning'
    return 'Imported','success'


def committed_receipt(db, fingerprint, message, expected_sections=0):
    """Fresh post-commit read only; uncertain readback must never claim rollback."""
    unavailable=dict(hash=fingerprint,status='Outcome not verified',level='warning',
        message='Import outcome could not be verified in Import History. Check the records before retrying.')
    try:
        history=db.get_import_history()
        if expected_sections:
            # Existing document/section identities are presentation evidence,
            # not a new account mapping or an import/persistence hook.
            balances=db.get_statement_balances()
            prefixes=('Safra document '+fingerprint,'Greek Revolut document '+fingerprint)
            sections=balances[balances.source.isin(prefixes)]
            keys=set(sections.statement_hash)
            if len(sections)!=expected_sections or len(keys)!=expected_sections:
                return unavailable
            rows=history[history.statement_hash.isin(keys)]
            if len(rows)!=expected_sections or set(rows.statement_hash)!=keys:
                return unavailable
        else:
            rows=history[history.statement_hash.eq(fingerprint)]
            if len(rows)!=1:
                return unavailable
        statuses=list(rows.duplicate_status.astype(str))
        warnings=[status for status in statuses if status not in ('Imported','Balance-only')]
        status=warnings[0] if warnings else 'Balance-only' if all(s=='Balance-only' for s in statuses) else 'Imported'
        level='warning' if warnings else 'success'
        return dict(hash=fingerprint,status=status,level=level,
                    message=message if level=='success' else status+'. Check Import History for the committed records and balance details.')
    except Exception:
        return unavailable
