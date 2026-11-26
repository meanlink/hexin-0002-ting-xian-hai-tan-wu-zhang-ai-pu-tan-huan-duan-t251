from fastapi import HTTPException

from .connectivity import ROUTES, check_routes
from .states import OrderState, SegmentState, TrialResult
from .storage import (lock_evidence, locked_row, new_code, segment_map, utc_now)

PENDING_SIGNATURE = OrderState.DRAFT


def validate_pairs(segments, retire, deploy):
    if retire is None or deploy is None or retire == deploy:
        raise HTTPException(422, '请选择两个不同且存在的毯段。')
    if segments[retire]['state'] != SegmentState.LAID or segments[deploy]['state'] != SegmentState.STANDBY:
        raise HTTPException(409, '需撤下铺设中的毯段，并启用备用毯段。请刷新当前铺设状态。')


def _provenance_missing(trial):
    """An inference that cannot name its fitting samples may have used a
    sample that has since been withdrawn, so it cannot be trusted to sign."""
    return (trial.get('prediction_state') == 'valid'
            and trial.get('predicted_result') is not None
            and not trial.get('prediction_samples'))


def validate_trial(trial, deploy):
    if trial is None or trial['segment_code'] != deploy:
        raise HTTPException(409, '换段测验必须来自拟铺设的毯段。')
    if trial['prediction_state'] == 'invalid' or _provenance_missing(trial):
        raise HTTPException(409, '该测验的模型推演已失效，请重新推演后再签发。')
    if trial['predicted_result'] != TrialResult.CLEAR or trial['observed_result'] != TrialResult.CLEAR:
        raise HTTPException(409, '拟铺段必须同时通过模型筛查和现场滚轮实测，且现场判读未被撤回。')


def _hold_reason(trial):
    if trial is None:
        return '换段测验不存在。'
    if trial['prediction_state'] == 'invalid':
        return '模型推演已失效（' + (trial['prediction_note'] or '需重新推演') + '）。'
    if _provenance_missing(trial):
        return '模型推演无法确认拟合样本，需重新推演。'
    if trial['predicted_result'] != TrialResult.CLEAR:
        return '模型判定未达到可通行阈值。'
    if trial['observed_result'] is None:
        if trial['observed_retracted_at'] is not None:
            return '现场判读已撤回，需重新登记判读。'
        return '尚缺现场滚轮判读。'
    if trial['observed_result'] != TrialResult.CLEAR:
        return '现场判读为受阻。'
    return None


def refresh_holds(db):
    """Re-evaluate every unsigned order against current, still-valid evidence."""
    orders = db.all('SELECT * FROM mat_orders WHERE state = %s FOR UPDATE',
                    (PENDING_SIGNATURE,))
    for order in orders:
        trial = db.one('SELECT * FROM roll_trials WHERE code = %s FOR UPDATE',
                       (order['trial_code'],))
        reason = _hold_reason(trial)
        if reason != order['hold_reason']:
            db.execute('UPDATE mat_orders SET hold_reason = %s WHERE code = %s',
                       (reason, order['code']))


def propose(db, form, actor):
    lock_evidence(db)
    segments = segment_map(db, lock=True)
    retire, deploy = form.retire_code, form.deploy_code
    if retire not in segments or deploy not in segments:
        raise HTTPException(404, '拟换的毯段不存在。')
    validate_pairs(segments, retire, deploy)
    start, end = form.tide_window.split('–')
    if end <= start:
        raise HTTPException(422, '换段窗口结束时刻必须晚于开始时刻。')
    trial = db.one('SELECT * FROM roll_trials WHERE code = %s', (form.trial_code,))
    validate_trial(trial, deploy)
    code = new_code('SW')
    db.execute(
        '''INSERT INTO mat_orders
           (code, retire_code, deploy_code, trial_code, tide_window, remarks, state,
            author_name, hold_reason)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
        (code, retire, deploy, form.trial_code, form.tide_window, form.remarks,
         OrderState.DRAFT, actor, _hold_reason(trial)),
    )
    return detail(db, code, segments)


def _live_evidence(trial):
    if trial is None:
        return None
    return {
        'trial_code': trial['code'],
        'clear_probability': float(trial['clear_probability']) if trial['clear_probability'] is not None else None,
        'predicted_result': trial['predicted_result'],
        'observed_result': trial['observed_result'],
        'sample_count': trial['sample_count'],
        'prediction_state': trial['prediction_state'],
        'prediction_note': trial['prediction_note'],
        'observed_retracted_at': trial['observed_retracted_at'],
        'signed': False,
    }


def _signed_evidence(order):
    return {
        'trial_code': order['trial_code'],
        'clear_probability': (float(order['signed_clear_probability'])
                              if order['signed_clear_probability'] is not None else None),
        'predicted_result': order['signed_predicted_result'],
        'observed_result': order['signed_observed_result'],
        'sample_count': order['signed_sample_count'],
        'prediction_state': 'valid',
        'prediction_note': None,
        'observed_retracted_at': None,
        'signed': True,
    }


def detail(db, code, segments=None):
    order = db.one('SELECT * FROM mat_orders WHERE code=%s', (code,))
    if order is None:
        raise HTTPException(404, '找不到换段令。')
    if order['state'] == OrderState.DRAFT:
        segments = segments if segments is not None else segment_map(db)
        order['routes'] = check_routes(segments.values(), order['retire_code'], order['deploy_code'])
        order['evidence'] = _live_evidence(
            db.one('SELECT * FROM roll_trials WHERE code=%s', (order['trial_code'],)))
    else:
        order['routes'] = [
            {'purpose': purpose, 'label': label, 'connected': True,
             'segments': order[f'signed_{purpose}_path'].split(',')}
            for purpose, label, _, _ in ROUTES
        ]
        order['evidence'] = _signed_evidence(order)
    order['held'] = order['hold_reason'] is not None
    return order


def approve(db, code, actor):
    # Signing and retraction both take the evidence lock first: whichever
    # transaction commits first decides the outcome.
    lock_evidence(db)
    order = locked_row(db, 'mat_orders', code)
    if order['state'] != OrderState.DRAFT:
        raise HTTPException(409, '仅草拟换段令可以签发。')
    trial = locked_row(db, 'roll_trials', order['trial_code'])
    # Re-derive the hold from the locked trial instead of trusting a stale flag.
    reason = _hold_reason(trial)
    if reason is not None:
        if reason != order['hold_reason']:
            db.execute('UPDATE mat_orders SET hold_reason = %s WHERE code = %s', (reason, code))
        raise HTTPException(409, '换段令已停签：' + reason)
    segments = segment_map(db, lock=True)
    retire, deploy = order['retire_code'], order['deploy_code']
    validate_pairs(segments, retire, deploy)
    validate_trial(trial, deploy)
    routes = check_routes(segments.values(), retire, deploy)
    broken = [route['label'] for route in routes if not route['connected']]
    if broken:
        raise HTTPException(409, '换段将切断 ' + '、'.join(broken))
    db.execute('UPDATE mat_segments SET state=%s WHERE code=%s', (SegmentState.LAID, deploy))
    db.execute('UPDATE mat_segments SET state=%s WHERE code=%s', (SegmentState.STANDBY, retire))
    db.execute(
        '''UPDATE mat_orders SET state=%s, signatory=%s, signed_at=%s,
           signed_access_path=%s, signed_rescue_path=%s,
           signed_clear_probability=%s, signed_predicted_result=%s,
           signed_observed_result=%s, signed_sample_count=%s, hold_reason=NULL
           WHERE code=%s''',
        (OrderState.APPROVED, actor, utc_now(),
         ','.join(routes[0]['segments']), ','.join(routes[1]['segments']),
         trial['clear_probability'], trial['predicted_result'],
         trial['observed_result'], trial['sample_count'], code),
    )
    return detail(db, code)


def hand(db, code, recipient):
    order = locked_row(db, 'mat_orders', code)
    if order['state'] != OrderState.APPROVED:
        raise HTTPException(409, '请先签发换段令，再交给当班人员。')
    db.execute(
        'UPDATE mat_orders SET state=%s, handed_to=%s, handed_at=%s WHERE code=%s',
        (OrderState.HANDED, recipient, utc_now(), code),
    )
    return detail(db, code)
