import anvil.server
import anvil.secrets
from anvil import tables
from .server_misc import authenticated_callable
from . import server_misc as sm
from . import network_interactor as ni
from . import request_interactor as ri
from .exceptions import RowMissingError, UnauthorizedError
from . import exchange_gateway
from .request_gateway import RequestRecord
from . import notifies as n
from . import helper as h
from . import parameters as p


repo = exchange_gateway


def reset_repo():
  global repo
  repo = exchange_gateway


def upcoming_match_dicts(user):
  # can shift to just returning exchanges
  out = []
  user_id = user.get_id()
  for exchange in repo.exchanges_by_user(user):
    exchange.set_my(user_id)
    if not exchange.my['complete_dt']:
      out.append(_match_dict(user_id, exchange))
  return out


def _match_dict(user_id, exchange):
  return {'other_user_ids': exchange.theirs['user_id'],
          'start_date': exchange.start_dt,
          'duration_minutes': exchange.exchange_format.duration,
          'note': exchange.exchange_format.note,
          'match_id': exchange.exchange_id,
          'user_names': {u_id: sm.get_other_user(u_id)['first_name'] for u_id in exchange.theirs['user_id']},
         }


def current_user_exchange(user, to_join=False, record=False):
  """Return earliest if multiple current"""
  import datetime
  out = None
  now_plus = sm.now() + datetime.timedelta(minutes=p.START_EARLY_MINUTES)
  exchange_records = list(repo.exchanges_by_user_starting_prior_to(user, now_plus, records=True))
  user_id = user.get_id()
  for er in sorted(exchange_records, key=lambda er: er.entity.start_dt):
    er.entity.set_my(user_id)
    if (to_join or er.entity.my['entered_dt']) and not er.entity.my['complete_dt']:
      out = er if record else er.entity
      break
  return out


def confirm_ready(user):
  """Mark a pinged user as ready, putting everyone in the chat once all are"""
  exchange_record = current_user_exchange(user, to_join=True, record=True)
  if exchange_record and not exchange_record.entity.already_commenced:
    others = [u for u in exchange_record.users if u != user]
    for u in others:
      u.update()
    if any(u['status'] == "pinged" for u in others):
      user['status'] = "waiting"
    else:
      exchange_record.commence()
  user.update()


@tables.in_transaction
def confirm_ready_in_transaction(user):
  confirm_ready(user)


@authenticated_callable
def join_exchange(exchange_id):
  from . import matcher
  user = sm.get_acting_user()
  _join_exchange_update(user, exchange_id)
  matcher.propagate_update_needed(user)
  return matcher.get_state(user.get_id(), force_refresh=True)


@tables.in_transaction
def _join_exchange_update(user, exchange_id):
  user_id = user.get_id()
  exchange_record = repo.ExchangeRecord.from_id(exchange_id)
  exchange = exchange_record.entity
  if user_id not in exchange.user_ids:
    raise UnauthorizedError("You are not a participant in that exchange.")
  if not exchange.current:
    return
  exchange.set_my(user_id)
  exchange.my['entered_dt'] = sm.now()
  exchange_record.save()
  if exchange.must_gather_first and not exchange.has_started:
    user['status'] = "waiting"
  else:
    for u in exchange_record.users:
      if u.get_id() in exchange.currently_matched_user_ids:
        u['status'] = "matched"


@sm.background_task_with_reporting
def prune_old_exchanges():
  """Switch to current=False old commenced exchanges for all users"""
  import datetime
  assume_complete = datetime.timedelta(hours=p.ASSUME_COMPLETE_HOURS)
  now = sm.now()
  cutoff_dt = now - assume_complete
  old_exchange_records = repo.exchanges_starting_prior_to(cutoff_dt, records=True)
  for er in old_exchange_records:
    er.end_in_transaction()


def prune_no_show_exchanges():
  """Complete no-show exchanges for all users"""
  if sm.DEBUG:
    print("_prune_no_show_exchanges")
  import datetime
  now = sm.now()
  exchange_records = repo.exchanges_starting_prior_to(now, records=True)
  for er in exchange_records:
    if not er.entity.any_appeared:
      duration = datetime.timedelta(minutes=er.entity.exchange_format.duration)
      if now > er.entity.start_dt + duration:
        er.end()


def ping(user, exchange, is_addition=False):
  """Notify the others in the exchange (or everyone, if `user` is None)"""
  anvil.server.launch_background_task(
    'pings',
    user_ids=[u_id for u_id in exchange.user_ids if user is None or u_id != user.get_id()],
    start=None if exchange.start_now else exchange.start_dt,
    duration=exchange.exchange_format.duration,
    added_user=user if is_addition else None,
  )    

  
@authenticated_callable
def init_match_form(user_id=""):
  """Return current_proptime id (or None), jitsi_code, duration (or Nones), my_slider_value
  
  Side effect: if already matched, set this_match['present']"""
  print(f"init_match_form, {user_id}")
  try:
    return _init_match_form_already_matched(user_id)
  except RowMissingError as err:
    return _init_match_form_not_matched(user_id)


def _init_match_form_already_matched(user_id):
  user = sm.get_acting_user(user_id)
  exchange_record = current_user_exchange(user, to_join=True, record=True)
  if not exchange_record: raise RowMissingError("no current exchange")
  exchange = exchange_record.entity
  exchange.start_appearance(sm.now())
  exchange_record.save()
  other_users = [u for u in exchange_record.users if u != user]
  _update_other_users(other_users)
  return dict(request_id=None,
              jitsi_code=h.new_jitsi_code() if user['status'] == "waiting" else exchange.room_code,
              duration=exchange.exchange_format.duration,
              my_slider_value=exchange.my['slider_value'],
              my_how_empathy=user['how_empathy'],
             )


def _init_match_form_not_matched(user_id):
  user = sm.get_acting_user(user_id)
  current_request = ri.now_request(user)
  if current_request:
    return _init_match_form_requesting(current_request)
  else:
    sm.warning(f"_init_match_form_not_matched request not found for {user_id}")
    return dict()


def _init_match_form_requesting(current_request):
  jitsi_code = h.new_jitsi_code()
  return dict(request_id=current_request.request_id,
              jitsi_code=jitsi_code,
              duration=current_request.exchange_format.duration,
             )


@authenticated_callable
def update_match_form(user_id=""):
  """Return match_state dict
  
  Side effects: Update match['present'], late notifications, confirm_wait"""
  user = sm.get_acting_user(user_id)
  exchange_record = current_user_exchange(user, to_join=True, record=True)
  if exchange_record:
    return _update_match_form_already_matched(user, exchange_record)
  else:
    return _update_match_form_not_matched(user)
  

def _update_match_form_already_matched(user, exchange_record):
  exchange = exchange_record.entity
  changed = bool(not exchange.my['appearances'])
  exchange.continue_appearance(sm.now())
  other_users = [u for u in exchange_record.users if u != user]
  user_ids_to_late_notify = exchange.user_ids_to_late_notify(sm.now())
  if user_ids_to_late_notify:
    _notify_late_for_chat(user_ids_to_late_notify, exchange_record, user)
    changed = True
    for u_id in user_ids_to_late_notify:
      exchange.participant_by_id(u_id)['late_notified'] = True
  if changed:
    er = repo.ExchangeRecord(exchange, exchange.exchange_id)
    er.save()
    _update_other_users(other_users)
  messages_out = ni.get_message_dicts(user, other_users[0]) if len(other_users) == 1 else ni.get_message_dicts(user, messages=repo.get_exchange_messages(exchange_record, user))
  out = dict(
    status=user['status'],
    them=_them(exchange, other_users),
    my_slider_value=exchange.my['slider_value'],
    message_items=messages_out,
  )
  if user['status'] == "waiting":
    out['waiting_note'] = _waiting_to_gather_note(exchange, other_users)
  else:
    out['jitsi_code'] = exchange.room_code
  return out


def _waiting_to_gather_note(exchange, other_users):
  if exchange.start_now:
    awaited = [u for u in other_users if u['status'] == "pinged"]
  else:
    awaited = [u for u in other_users if not exchange.participant_by_id(u.get_id())['entered_dt']]
  names = h.series_str([u['first_name'] for u in awaited])
  return f"The chat will begin once everyone is here. Waiting for {names}..." if awaited else ""


def _update_other_users(other_users):
  with tables.batch_update:
    for u in other_users:
      u['update_needed'] = True
        
def _them(exchange, other_users):
  return [dict(
    name=u['first_name'],
    how_empathy=u['how_empathy'],
    slider_value=exchange.participant_by_id(u.get_id())['slider_value'],
    external=exchange.participant_by_id(u.get_id())['video_external'],
    complete=exchange.participant_by_id(u.get_id())['complete_dt'],
  ) for u in other_users]


def _notify_late_for_chat(user_ids_to_late_notify, exchange_record, user):
  anvil.server.launch_background_task(
    'late_notify',
    [u for u in exchange_record.users if u.get_id() in user_ids_to_late_notify],
    exchange_record.entity.start_dt,
    [u for u in exchange_record.users if u.get_id() not in user_ids_to_late_notify],
  )

  
def _update_match_form_not_matched(user):
  from . import matcher
  request_record = ri.now_request(user, record=True)
  if request_record:
    ri.confirm_wait(request_record)
  matcher.propagate_update_needed(user)
  return dict(
    status=user['status'],
    waiting_note=ri.waiting_note(user, request_record.entity) if request_record else "",
  )


class ExchangeLeaver:
  """Takes a user out of an exchange, deciding what that means for the others"""
  @tables.in_transaction
  def leave(self, user, exchange_id=None):
    """Take user out of the specified exchange (or else their current one)

    Afterward, self.outcome is one of:
      None: there was nothing to leave
      "continues": enough people remain
      "waiting": it hadn't started yet, so the others go back to waiting for someone else to join
      "cancelled": the exchange is over for everyone
    """
    self.outcome = None
    self.users_to_notify = []
    exchange_record = (
      repo.ExchangeRecord.from_id(exchange_id) if exchange_id
      else current_user_exchange(user, to_join=True, record=True)
    )
    if not exchange_record or not exchange_record.entity.current or user.get_id() not in exchange_record.entity.user_ids:
      return
    exchange = self.exchange = exchange_record.entity
    exchange.set_my(user.get_id())
    others = [p for p in exchange.others if not p['complete_dt']]
    self.has_started = exchange.has_started
    self.remaining_user_ids = [p['user_id'] for p in others if p['entered_dt'] or not self.has_started]
    not_entered_ids = [p['user_id'] for p in others if not p['entered_dt']]
    others_rows = [u for u in exchange_record.users if u != user]
    self.outcome = self._outcome(exchange, others_rows)
    if self.outcome == "continues":
      self._leave_others_to_continue(exchange_record, user)
      if self.has_started:
        return
    elif self.outcome == "waiting":
      self._return_others_to_waiting(exchange_record, others_rows)
      if exchange.start_now:
        return # they'll see this for themselves
    else:
      exchange.my['complete_dt'] = sm.now() if exchange.my['entered_dt'] else None
      if exchange.my['entered_dt'] or exchange.start_now:
        user['status'] = None
      exchange_record.save()
      exchange_record.end()
    self.users_to_notify = [u for u in others_rows if u.get_id() in (not_entered_ids if self.has_started else self.remaining_user_ids)]

  def _outcome(self, exchange, others_rows):
    n_remaining = len(self.remaining_user_ids)
    min_size = max((p['min_size'] for p in exchange.others), default=exchange.min_size)
    max_size = min((p['max_size'] for p in exchange.others), default=exchange.max_size)
    if self.has_started:
      return "continues" if n_remaining >= min_size else "cancelled"
    remaining_rows = [u for u in others_rows if u.get_id() in self.remaining_user_ids]
    if n_remaining < 2 or not are_linked(remaining_rows, max_size):
      return "cancelled"
    if n_remaining >= min_size:
      return "continues"
    request_by_user = {rr.entity.user: rr.entity for rr in self._request_records(exchange)}
    is_too_late = not exchange.start_now and any(r.is_expired(sm.now()) for r in request_by_user.values())
    return "cancelled" if is_too_late else "waiting"

  def _request_records(self, exchange):
    return [
      RequestRecord.from_id(p['request_id']) for p in exchange.participants
      if p['user_id'] in self.remaining_user_ids
    ]

  def _leave_others_to_continue(self, exchange_record, user):
    exchange = exchange_record.entity
    had_entered = bool(exchange.my['entered_dt'])
    if had_entered:
      user['status'] = None
    if self.has_started and had_entered:
      exchange.my['complete_dt'] = sm.now() # still listed, so that the others can see who has left
    else:
      RequestRecord.from_id(exchange.my['request_id']).close()
      exchange.participants.remove(exchange.my)
      exchange.set_my(self.remaining_user_ids[0])
    exchange_record.save()
    if not exchange.already_commenced or not (exchange.start_now or had_entered):
      self._reopen_requests(exchange)

  def _return_others_to_waiting(self, exchange_record, others_rows):
    exchange = exchange_record.entity
    exchange_record.end()
    self._reopen_requests(exchange)
    if exchange.start_now:
      for u in others_rows:
        u['status'] = "requesting"

  def _reopen_requests(self, exchange):
    now = sm.now()
    for rr in self._request_records(exchange):
      if exchange.start_now:
        rr.entity.expire_dt = ri.waiting_expire_dt()
      if not rr.entity.is_expired(now):
        rr.entity.current = True
        if rr.entity.is_acceptance:
          rr.entity.with_users = [u_id for u_id in self.remaining_user_ids if u_id != rr.entity.user]
        rr.save()

  def look_for_replacement(self):
    """Match those remaining with anyone else who is already waiting, returning whether successful"""
    if self.exchange.start_now or self.exchange.already_commenced:
      return False
    manager = ri.RequestManager()
    manager.rematch(self._request_records(self.exchange)[0].record_id)
    if manager.exchange:
      ping(None, manager.exchange)
    return bool(manager.exchange)


def are_linked(users, max_size):
  from .matching import Eligibility
  return Eligibility([], users=users).are_linked([u.get_id() for u in users], max_size)


def leave_exchange(user, exchange_id):
  _leave(user, exchange_id)


def leave_current_exchange(user):
  _leave(user)


def _leave(user, exchange_id=None):
  leaver = ExchangeLeaver()
  leaver.leave(user, exchange_id)
  if leaver.outcome is None:
    user['status'] = None if exchange_id is None else user['status']
    return
  if leaver.outcome != "cancelled" and not leaver.has_started and leaver.look_for_replacement():
    return
  start_dt = None if leaver.exchange.start_now else leaver.exchange.start_dt
  for u in leaver.users_to_notify:
    name = sm.name(user, to_user=u)
    if leaver.outcome == "cancelled":
      n.notify_match_cancel_bg(u, start=start_dt, canceler_name=name)
    else:
      others = [sm.get_other_user(u_id) for u_id in leaver.remaining_user_ids if u_id != u.get_id()]
      other_names = h.series_str([sm.name(u2, to_user=u) for u2 in others])
      next_step = (
        f"You're still scheduled to meet with {other_names}." if leaver.outcome == "continues"
        else f"You and {other_names} are now waiting for someone else to join. We'll let you know if someone does."
      )
      n.notify_essential_bg(
        u, "change to your upcoming chat",
        f"{name} is no longer able to join your empathy chat, scheduled to start {n.when_str(start_dt, u)}. {next_step}",
      )


@authenticated_callable
def match_complete(user_id=""):
  """Switch 'complete' to true in matches table for user"""
  print(f"match_complete, {user_id}")
  from . import matcher
  user = sm.get_acting_user(user_id)
  leave_current_exchange(user)
  matcher.propagate_update_needed()


@authenticated_callable
def cancel_match(match_id, user_id=""):
  """Cancel pending match"""
  from . import matcher
  print(f"cancel_match, {match_id}, {user_id}")
  user = sm.get_acting_user(user_id)
  leave_exchange(user, match_id)
  matcher.propagate_update_needed(user)
  return matcher.get_state(user.get_id(), force_refresh=True)

 
@authenticated_callable
def add_chat_message(message="[blank test message]", user_id=""):
  print(f"add_chat_message, {user_id}, '[redacted]'")
  user = sm.get_other_user(user_id)
  exchange_record = current_user_exchange(user, record=True)
  if len(exchange_record.users) <= 2:
    repo.add_chat(
      from_user=user,
      message=anvil.secrets.encrypt_with_key("new_key", message),
      now=sm.now(),
      users=exchange_record.users,
    )
  else:
    repo.add_exchange_message(
      from_user=user,
      message=anvil.secrets.encrypt_with_key("new_key", message),
      now=sm.now(),
      exchange_record=exchange_record,
    )
  return _update_match_form_already_matched(user, exchange_record)


@authenticated_callable
def update_my_external(my_external, user_id=""):
  print(f"update_my_external, {my_external}, {user_id}")
  user = sm.get_acting_user(user_id)
  exchange_record = current_user_exchange(user, record=True)
  if exchange_record:
    exchange_record.entity.my['video_external'] = bool(my_external)
    exchange_record.save()
  else:
    print("Exchange record not available to record my_external")


@authenticated_callable
def submit_slider(value, user_id=""):
  print(f"submit_slider, '[redacted]', {user_id}")
  user = sm.get_acting_user(user_id)
  exchange_record = current_user_exchange(user, record=True)
  exchange_record.entity.my['slider_value'] = value
  exchange_record.save()
  exchange = exchange_record.entity
  other_users = [u for u in exchange_record.users if u != user]
  _update_other_users(other_users)
  return _them(exchange, other_users)
