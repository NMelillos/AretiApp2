"""Executive balance list using the existing latest/approved-monthly-FX snapshot."""
from html import escape
import re
from financial_decimal import optional_decimal, exact_sum, cents
from latest_import_balances import snapshot, fresh_closing
from datetime import date, datetime
from zoneinfo import ZoneInfo


def currency_totals(rows):
    grouped={}
    for row in rows:
        value=optional_decimal(row.get('Closing balance'))
        if row.get('Status')=='IMPORTED' and row.get('Verification')=='SOURCE RECONCILIATION NOT VERIFIED' and value is not None:
            grouped.setdefault(row['Currency'],[]).append(value)
    return {key:exact_sum(values) for key,values in sorted(grouped.items())}


def compact_model(rows,section_name='Deposits'):
    visible=[]; included=[]; missing_rate=unverified=0
    def closing_order(row):
        try:return date.fromisoformat(str(row.get('Statement end date') or ''))
        except ValueError:return date.max  # Unknown dates last; freshness remains red.
    for row in sorted(rows, key=lambda r: (str(r.get('Bank') or '').casefold(), str(r.get('Account name') or '').casefold(), closing_order(r), str(r.get('Account number') or ''))):
        native=optional_decimal(row.get('Closing balance'))
        from balance_report_sections import eligible as section_eligible
        qualified=section_eligible(row,section_name,require_usd=False)
        usd=optional_decimal(row.get('Closing balance converted to USD')) if qualified else None
        if qualified and usd is None:
            missing_rate+=1
        elif not qualified:
            unverified+=1
        if usd is not None: included.append(usd)
        visible.append(dict(account=str(row.get('Account name') or row.get('Account number') or 'Unknown account'),
            currency=str(row.get('Currency') or ''),closing=native,usd=usd,
            bank=str(row.get('Bank') or ''),import_date=str(row.get('Transaction Import Date') or '—'),
            balance_import_date=str(row.get('Balance Import Date') or '—'),
            account_number=str(row.get('Account number') or ''),closing_date=str(row.get('Statement end date') or ''),
            status=str(row.get('Status') or '')))
    return visible,exact_sum(included),missing_rate,unverified


def _section_html(rows, generated_at=None,section_name='Deposits',grand=None,show_grand=False,available_footer=None):
    generated_at=generated_at or datetime.now(ZoneInfo('Europe/Nicosia'))
    visible,total,_,_=compact_model(rows,section_name)
    attention=any(row.get('Status') in ('NO IMPORT','INCOMPLETE') for row in rows)
    def money(value):
        if value is None:return '—'
        return format(cents(value),',.2f')
    labels=('Bank','Account','Account Number','Transaction Import Date','Balance Import Date','Statement Closing Date','Currency','Closing Balance','Closing Balance USD')
    table='<div style="overflow-x:auto"><table class="compact-balances" style="font-size:10px;line-height:1.05;border-collapse:collapse;width:max-content;table-layout:auto"><thead><tr>'
    table+=''.join('<th style="padding:1px 2px;white-space:normal;max-width:82px;line-height:1.05;text-align:left">'+label.replace(' ','<br>',1)+'</th>' for label in labels)
    table+='</tr></thead><tbody>'
    for row in visible:
        table+='<tr>'
        values=(row['bank'],row['account'],row['account_number'],row['import_date'],row['balance_import_date'],row['closing_date'] or '—',row['currency'],money(row['closing']),money(row['usd']))
        for index,value in enumerate(values):
            style='padding:1px 2px;white-space:nowrap;'
            if index in (0,1,2):style+='overflow:hidden;text-overflow:ellipsis;'
            if index==1:style+='max-width:210px;overflow:hidden;text-overflow:ellipsis;'
            if index in (3,4):style+='color:#000000;'
            if index==5:style+='color:'+('#146b36' if fresh_closing(value,generated_at) else '#b42318')+';'
            if index>=7:style+='text-align:right;'
            if index>=7 and row['status'] in ('NO IMPORT','INCOMPLETE') and value=='—':style+='color:#b42318;'
            table+='<td title="'+escape(str(value),quote=True)+'" style="'+style+'">'+escape(str(value))+'</td>'
        table+='</tr>'
    table+='</tbody><tfoot><tr><th colspan="8" style="padding:2px;text-align:right;white-space:nowrap">'+section_name.upper()+' USD TOTAL</th><th style="padding:2px;text-align:right;white-space:nowrap">'+format(total,',.2f')+'</th></tr>'
    if show_grand:
        table+='<tr><th colspan="8" style="padding:2px;text-align:right">Grand Total</th><th style="padding:2px;text-align:right;'+('color:#b42318;' if attention and grand is None else '')+'">'+('NOT AVAILABLE' if grand is None else format(grand,',.2f'))+'</th></tr>'
        if grand is None:table+='<tr><td colspan="9">Grand Total withheld: current Setup USD coverage is incomplete. Partial section sums are not a final total.</td></tr>'
    if available_footer is not None:
        value,note=available_footer
        table+='<tr><th colspan="8" style="padding:2px;text-align:right;white-space:nowrap">Grand Total (available balances only)</th><th style="padding:2px;text-align:right;white-space:nowrap;'+('color:#b42318;' if attention and value=='NOT AVAILABLE' else '')+'">'+value+'</th></tr>'
    table+='</tfoot></table></div>'
    if available_footer is not None:table+='<div>'+note+'</div>'
    return table


def compact_html(rows,generated_at=None,*,third_available_total=False):
    from balance_report_sections import partition,grand_total
    from latest_import_balances import align_balance_tables
    grand=grand_total(rows)
    available_footer=None
    if third_available_total:
        from balance_report_sections import totals, eligible, section
        excluded=[row for row in rows if not eligible(row,section(row))]
        missing=sum(row.get('Status')=='NO IMPORT' for row in excluded)
        other=len(excluded)-missing
        available=exact_sum(totals(rows).values()) if len(excluded)<len(rows) else None
        value='$'+format(available,',.2f') if available is not None else 'NOT AVAILABLE'
        note=f'Excludes {missing} accounts with no current imported balance.'
        if other:note+=f' Also excludes {other} accounts without eligible USD balances.'
        available_footer=(value,note)
    document=''.join('<h3 style="margin:3px 0;font-size:11px;line-height:1.1">'+name+'</h3>'+_section_html(group,generated_at,name,grand,name=='Debts' and not third_available_total,available_footer if name=='Debts' else None) for name,group in partition(rows).items())
    if any(row.get('Status') in ('NO IMPORT','INCOMPLETE') for row in rows):
        # The Grand Total footer belongs to both sections, including an empty
        # Debts table when the unavailable account is in Deposits.
        document=re.sub(r'(<th\b[^>]*style=")([^"]*)(">NOT AVAILABLE</th>)',
                        lambda match:match[1]+match[2]+('' if 'color:#b42318' in match[2] else 'color:#b42318;')+match[3],document)
    return align_balance_tables(document)


def render(st,db,*,third_available_total=False):
    try:rows,_,_=snapshot(db)
    except Exception:
        st.error('Latest Import Balances is temporarily unavailable. Please try again.');return
    st.markdown('<div class="executive-section-title">5. Latest Import Balances</div>',unsafe_allow_html=True)
    st.markdown(compact_html(rows,third_available_total=third_available_total),unsafe_allow_html=True)
    if third_available_total:
        st.caption('INTERIM PARTIAL REPORT: available eligible USD balances only; not a complete portfolio Grand Total. Accounts with no approved FX rate and unverified balances remain excluded. Details: Latest Import Balances page.')
    else:
        st.caption('INTERIM PARTIAL REPORT: current Setup accounts; separate signed Deposits and Debts USD sums. Grand Total is available only with complete eligible USD coverage. Accounts with no approved FX rate and unverified balances remain excluded. Details: Latest Import Balances page.')
