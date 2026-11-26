"""Field verdicts, withdrawal of a mistaken verdict, and model inference."""

from fastapi import HTTPException

from infra.db import tx

from . import orders
from .classifier import predict
from .storage import bump_epoch, lock_evidence, locked_row, new_code, utc_now


def _training_rows(db, probe_code):
    """Judged trials that may still be fitted: withdrawn samples drop out and
    the probe's own verdict is always left out so the prediction stays honest."""
    return db.all(
        '''SELECT * FROM roll_trials
           WHERE observed_result IS NOT NULL AND code <> %s
           ORDER BY code''',
        (probe_code,),
    )


def record(db, form):
    if db.one('SELECT code FROM mat_segments WHERE code = %s', (form.segment_code,)) is None:
        raise HTTPException(404, '毯段不存在。')
    code = new_code('RB')
    db.execute(
        '''INSERT INTO roll_trials
           (code, segment_code, observed_at, slope_pct, moisture_pct, rut_mm, observed_result)
           VALUES (%s,%s,%s,%s,%s,%s,%s)''',
        (code, form.segment_code, utc_now(), form.slope_pct, form.moisture_pct,
         form.rut_mm, form.observed_result),
    )
    return db.one('SELECT * FROM roll_trials WHERE code = %s', (code,))


def confirm(db, code, outcome):
    lock_evidence(db)
    row = locked_row(db, 'roll_trials', code)
    if row['observed_result'] is not None:
        raise HTTPException(409, '现场结果已登记，如需更正请先撤回本次判读。')
    if row['predicted_result'] is None:
        raise HTTPException(409, '请先完成模型推演，再登记这次实测结果。')
    if row['prediction_state'] != 'valid':
        raise HTTPException(409, '模型推演已失效，请重新推演后再登记现场结果。')
    db.execute('UPDATE roll_trials SET observed_result = %s WHERE code = %s', (outcome, code))
    return db.one('SELECT * FROM roll_trials WHERE code = %s', (code,))


def retract(db, code, actor, reason=''):
    """Withdraw a field verdict that was entered the wrong way round."""
    # The evidence lock is taken before the trial row, matching signing and
    # inference, so concurrent retract/sign requests settle strictly by
    # whichever commits first.
    lock_evidence(db)
    row = locked_row(db, 'roll_trials', code)
    if row['observed_result'] is None:
        raise HTTPException(409, '这条测验没有可撤回的现场判读。')
    db.execute(
        '''UPDATE roll_trials
           SET observed_retracted_result = observed_result,
               observed_result = NULL,
               observed_retracted_at = %s,
               observed_retracted_by = %s,
               observed_retract_reason = %s
           WHERE code = %s''',
        (utc_now(), actor, reason, code),
    )
    bump_epoch(db)
    # Any inference that consumed the withdrawn sample, or that cannot show
    # which samples it consumed, stops counting at once.
    db.execute(
        '''UPDATE roll_trials
           SET prediction_state = 'invalid',
               prediction_note = '拟合样本已撤回，需重新推演'
           WHERE predicted_result IS NOT NULL
             AND (prediction_samples IS NULL OR prediction_samples = ''
                  OR FIND_IN_SET(%s, prediction_samples) > 0)''',
        (code,),
    )
    orders.refresh_holds(db)
    return db.one('SELECT * FROM roll_trials WHERE code = %s', (code,))


def classify_job(payload):
    code = payload['code']
    with tx() as db:
        # Holding the evidence lock for the whole transaction means a
        # withdrawal cannot slip in between this fit and its commit: either
        # the withdrawal already happened (so its sample is excluded below),
        # or it happens afterwards and invalidates this result before anyone
        # can sign against it.
        epoch = lock_evidence(db)
        probe = locked_row(db, 'roll_trials', code)
        if probe['prediction_state'] == 'valid' and probe['predicted_result'] is not None:
            # Re-running an already valid inference still settles held orders.
            orders.refresh_holds(db)
            samples = (probe['prediction_samples'] or '')
            return {'code': code, 'predicted_result': probe['predicted_result'],
                    'clear_probability': float(probe['clear_probability']),
                    'sample_count': probe['sample_count'],
                    'sample_codes': [item for item in samples.split(',') if item],
                    'epoch': probe['prediction_epoch']}
        if probe['observed_result'] is not None and probe['predicted_result'] is None:
            raise ValueError('模型仅推演未登记判读的测验，以便留出现场验证。')
        rows = _training_rows(db, code)
        result = predict(rows, probe)
        samples = ','.join(sorted(row['code'] for row in rows))
        db.execute(
            '''UPDATE roll_trials
               SET predicted_result=%s, clear_probability=%s, sample_count=%s,
                   prediction_samples=%s, prediction_epoch=%s,
                   prediction_state='valid', prediction_note=NULL
               WHERE code=%s''',
            (result['predicted_result'], result['clear_probability'], result['sample_count'],
             samples, epoch, code),
        )
        orders.refresh_holds(db)
    return {'code': code, **result, 'sample_codes': samples.split(','), 'epoch': epoch}
