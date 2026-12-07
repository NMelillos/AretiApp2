"""Statement-scoped Sapphire consent. No aliases, schema or financial writes."""
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone

_KEY = secrets.token_bytes(32)
FIELDS = ('id', 'account_name', 'bank', 'account_number', 'currency')


def identity(account):
    return {k: str(account.get(k, '')) for k in FIELDS}


def candidates(proof, accounts):
    from sapphire_balance_metadata import compact
    return [a for a in accounts.to_dict('records')
            if compact(a['bank']) == 'SAPPHIRECHASE' and a['currency'] == 'USD'
            and compact(a['account_name'])
            and compact(a['account_name']) in compact(proof['source_text'])]


def target(proof, account, accounts):
    from sapphire_balance_metadata import compact, SapphireSourceError
    rows = candidates(proof, accounts)
    # Never redirect an identifier that already belongs to another Setup row.
    owners = [a for a in accounts.to_dict('records')
              if compact(a['bank']) == 'SAPPHIRECHASE'
              and compact(a['account_number']) == proof['account_number']]
    selected = [a for a in rows if identity(a) == identity(account)]
    if (len(rows) != 1 or len(selected) != 1 or owners
            or not str(account.get('id', '')).strip()
            or not str(account.get('account_number', '')).isdigit()):
        raise SapphireSourceError('Sapphire association is ambiguous or conflicts with Setup; no association allowed.')
    return selected[0]


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def confirm(frame, account, accounts, actor, source_hash, entered_number, checked):
    from sapphire_balance_metadata import validate_activity, SapphireSourceError
    proof = frame.attrs['sapphire_source']
    validate_activity(frame, proof)
    canonical = target(proof, account, accounts)
    if (not actor or not checked or entered_number.strip() != proof['account_number']
            or source_hash != frame.attrs.get('sapphire_document_hash')):
        raise SapphireSourceError('Explicit signed-in confirmation of the complete statement number is required.')
    consent = dict(account=identity(canonical), source_number=proof['account_number'],
                   source_hash=source_hash, actor=str(actor),
                   confirmed_at=datetime.now(timezone.utc).isoformat(timespec='seconds'))
    return dict(consent=consent, signature=hmac.new(_KEY, _encoded(consent), hashlib.sha256).hexdigest())


def validate(frame, proof, account, accounts):
    from sapphire_balance_metadata import SapphireSourceError
    target(proof, account, accounts)
    token = frame.attrs.get('sapphire_association') or {}
    consent = token.get('consent') or {}
    expected = hmac.new(_KEY, _encoded(consent), hashlib.sha256).hexdigest()
    if (not hmac.compare_digest(str(token.get('signature', '')), expected)
            or consent.get('account') != identity(account)
            or consent.get('source_number') != proof['account_number']
            or not consent.get('source_hash')
            or consent.get('source_hash') != frame.attrs.get('sapphire_document_hash')
            or not consent.get('actor')):
        raise SapphireSourceError('Confirm this Sapphire statement association before previewing or importing.')
    return consent


def render(st, frame, account, accounts, actor):
    """Authenticated Import UI only; confirmation does not persist any data."""
    proof = frame.attrs['sapphire_source']
    canonical = target(proof, account, accounts)
    key = hashlib.sha256(_encoded(dict(account=identity(canonical),
                         source=frame.attrs['sapphire_document_hash'], actor=actor))).hexdigest()
    state_key = 'sapphire_consent_' + key
    st.info(f"The statement number ends {proof['account_number'][-4:]}; the existing account ends "
            f"{str(canonical['account_number'])[-4:]}. Confirm only if this statement belongs to "
            f"{canonical['account_name']}'s existing Sapphire account. The reason for the number change is unconfirmed.")
    if state_key not in st.session_state:
        entered = st.text_input('Enter the complete account number printed on this statement', key=key+'_number')
        checked = st.checkbox('I verified that this statement belongs to the selected existing account.', key=key+'_verified')
        if st.button('Confirm Sapphire statement association', key=key+'_confirm', disabled=not checked):
            st.session_state[state_key] = confirm(frame, canonical, accounts, actor,
                frame.attrs['sapphire_document_hash'], entered, checked)
        else:
            st.stop()
    frame.attrs['sapphire_association'] = st.session_state[state_key]
    consent = validate(frame, proof, canonical, accounts)
    if consent['actor'] != actor:
        raise ValueError('Sapphire reviewer changed; confirm again.')
    st.success('Association confirmed for this statement only. Existing account and history preserved. Preview only until Import statement is selected.')
