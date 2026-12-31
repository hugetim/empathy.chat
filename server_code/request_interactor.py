import anvil.server
from anvil import tables
from .requests import Request, Requests, ExchangeProspect, have_conflicts
from .exchanges import Exchange
from .groups import Group
from .relationship import Relationship
from .matching import Eligibility, potential_matches, open_groups, selected_exchange, relationships, is_included
from . import request_gateway
from . import exchange_gateway
from . import portable as port
from . import parameters as p
from . import server_misc as sm
from . import exchange_interactor as ei
from . import connections as c
from . import notifies as n
from . import helper as h
from .exceptions import InvalidRequestError
from copy import deepcopy


UNAVAILABLE_MESSAGE = "Sorry, that empathy chat request is no longer available."


repo = request_gateway
exchange_repo = exchange_gateway

def reset_repo():
  global repo, exchange_repo
  repo = request_gateway
  exchange_repo = exchange_gateway


def accept_request(user, request_id, users_accepting=(), eligibility=None):
  """Join the user who made this request, along with `users_accepting` (ids of any others who already have)

  `eligibility`: who else may join, as a dict of eligible_* arguments (default: whoever the user last chose for a request)
  """
  host_request = repo.RequestRecord.from_id(request_id).entity
  others_accepting = [
    r for r in repo.current_requests()
    if r.user in users_accepting and r.has_same_slot(host_request)
  ]
  if not host_request.current or len(others_accepting) != len(users_accepting):
    raise InvalidRequestError(UNAVAILABLE_MESSAGE)
  accepted = ExchangeProspect([host_request, *others_accepting])
  add_requests(user, Requests([Request.to_accept(user.get_id(), accepted, eligibility or _default_eligibility(user))]))


def _default_eligibility(user):
  if not user['default_request']:
    return dict(eligible_all=True)
  eligibility = dict(user['default_request']['eligible'])
  group_ids = eligibility.pop('eligible_groups', [])
  return dict(eligible_groups=[Group(group_id=g_id) for g_id in group_ids if repo.get_group_row_by_id(g_id)], **eligibility)


def add_requests(user, requests, link_key=""):
  """Return prop_id (None if cancelled or matching with another proposal)
  
  Side effects: Update proposal tables with additions, if valid; match if appropriate; notify
  """
  if link_key and not [invite for invite in requests.eligible_invites if invite.link_key==link_key]:
    sm.warning("add_requests requests missing {link_key} eligible_invite")
  return edit_requests(user, requests)


def edit_requests(user, requests):
  """Return prop_id (None if cancelled or matching with another proposal)
  
  Side effects: Update proposal tables with revision, if valid; match if appropriate; notify
  """
  sm.my_assert(h.all_equal([r.or_group_id for r in requests]), "same or_group")
  for request in requests:
    repo.get_exchange_format_row(request.exchange_format) # adds any new row now, since this lookup's cache would outlive a retried transaction
  manager = RequestManager()
  manager.check_and_save(user, requests)
  if manager.exchange:
    ei.ping(user, manager.exchange, is_addition=manager.is_addition)
  elif requests[0].is_acceptance:
    _notify_acceptance(user, requests[0], "has accepted", "We'll let you know once there are enough people.")
  else:
    manager.notify_edit()
  _notify_released(user, manager.released)
  return requests.or_group_id


def _check_requests_valid(user, requests, user_prev_requests):
  if user['trust_level'] < 3:
    for request in requests:
      if request.eligible > 2:
        raise InvalidRequestError("Not allowed to invite beyond 2nd degree links")
      # also check eligibility to invite specific users and groups?
  if have_conflicts(list(requests) + list(user_prev_requests)):
    raise InvalidRequestError("New requests have a time conflict with your existing requests.")
  # also check for current/upcoming exchange conflicts...
  # ...by pulling in requests associated with upcoming exchanges to have_conflicts() call


class RequestManager:
  """Saves a user's new or edited requests, scheduling an exchange if they complete a group"""
  def _init(self, user):
    self.now = sm.now()
    user.update()
    self._user = user
    self._user_id = user.get_id()
    self.exchange = None
    self.is_addition = False # whether joining an exchange already scheduled
    self.released = [] # others' acceptances of requests that are no longer available

  @tables.in_transaction
  def check_and_save(self, user, requests):
    self._init(user)
    requests = Requests(deepcopy(requests))
    other_records, related_prev_records, unrelated_prev_requests = _relevant_request_records(requests, user, self.now)
    self._related_prev_requests = Requests([rr.entity for rr in related_prev_records])
    _check_requests_valid(user, requests, unrelated_prev_requests)
    other_records = _prune_expired(other_records, self.now)
    prior_acceptances = [
      rr for rr in repo.acceptances_of(user, records=True)
      if any(rr.entity.has_same_slot(prev) for prev in self._related_prev_requests)
    ]
    exchange_prospects, booked_records = self._find_matches(requests, other_records)
    if requests[0].is_acceptance:
      exchange_prospects = [ep for ep in exchange_prospects if set(requests[0].with_users) <= set(ep.users)]
      if not exchange_prospects:
        raise InvalidRequestError(UNAVAILABLE_MESSAGE)
    match = selected_exchange(exchange_prospects)
    if match:
      requests = Requests([match.my_request(self._user_id)]) # the others in the or_group are no longer needed
    self._save_requests(requests, related_prev_records)
    self._release_acceptances(prior_acceptances, requests, match)
    if match:
      self._schedule(match, booked_records)
    elif requests.start_now:
      user['status'] = "requesting"
    self._requests = requests

  @tables.in_transaction
  def rematch(self, request_id):
    """Look for a match for a request that has just been reopened"""
    request_record = repo.RequestRecord.from_id(request_id)
    self._init(request_record.user)
    request = request_record.entity
    other_records, _, _ = _relevant_request_records([request], self._user, self.now)
    other_records = _prune_expired(other_records, self.now)
    exchange_prospects, booked_records = self._find_matches([request], other_records)
    match = selected_exchange(exchange_prospects) if request.current else None
    if match:
      self._schedule(match, booked_records)

  def _find_matches(self, requests, other_records):
    other_requests = [rr.entity for rr in other_records]
    other_request_ids = {r.request_id for r in other_requests}
    booked_records = [er for er in exchange_repo.current_exchanges(records=True) if other_request_ids.intersection(er.entity.request_ids)]
    eligibility = Eligibility(other_records, self._user, requests)
    exchange_prospects = potential_matches(
      requests, other_requests,
      booked=[er.entity.request_ids for er in booked_records],
      is_allowed=eligibility.is_allowed,
    )
    return exchange_prospects, booked_records

  def _save_requests(self, requests, related_prev_records):
    kept_ids = {r.request_id for r in requests}
    self.released += _withdraw([rr for rr in related_prev_records if rr.record_id not in kept_ids])
    prev_records = {rr.record_id: rr for rr in related_prev_records}
    for request in requests:
      request_record = prev_records.get(request.request_id)
      if request_record:
        request.create_dt = request_record.entity.create_dt
        request_record.entity = request
      else:
        request_record = repo.RequestRecord(request, request.request_id)
      request_record.save()
      request.request_id = request_record.record_id

  def _release_acceptances(self, acceptance_records, requests, match):
    """Release acceptances of the user's requests that no longer work after an edit"""
    eligibility = Eligibility(acceptance_records, self._user, requests)
    already_released_ids = {rr.record_id for rr in self.released}
    for rr in acceptance_records:
      is_matched = bool(match) and rr.record_id in match.request_ids
      if not is_matched and rr.record_id not in already_released_ids:
        if match or not potential_matches(requests, [rr.entity], is_allowed=eligibility.is_allowed):
          self.released += _release(rr, self._user_id)

  def _schedule(self, match, booked_records):
    """Save the matched requests as an exchange, or add to the one already scheduled for some of them"""
    self.exchange = Exchange.from_exchange_prospect(match, self.now)
    exchange_record = next((er for er in booked_records if set(er.entity.request_ids).intersection(match.request_ids)), None)
    if exchange_record:
      self.is_addition = True
      prior_user_ids = exchange_record.entity.user_ids
      exchange_record.entity.participants.extend([p for p in self.exchange.participants if p['user_id'] not in prior_user_ids])
      self.exchange = exchange_record.entity
    else:
      exchange_record = exchange_repo.ExchangeRecord(self.exchange)
    exchange_record.save()
    self.exchange.exchange_id = exchange_record.record_id
    self._cancel_alternatives(match)
    if match.is_full or match.start_now:
      exchange_record.close_requests()
    self._update_exchange_user_statuses(exchange_record.users)

  def _cancel_alternatives(self, match):
    or_group_ids = [r.or_group_id for r in match]
    alternatives = [rr for rr in repo.requests_by_or_group(or_group_ids, records=True) if rr.record_id not in match.request_ids]
    self.released += _withdraw(alternatives)
    for rr in repo.current_requests(records=True):
      if rr.record_id not in match.request_ids:
        for r in match:
          if r.user in rr.entity.with_users and r.has_same_slot(rr.entity):
            self.released += _release(rr, r.user)
    # for anyone in this exchange, any alternative times they accepted are no longer needed
    unneeded = [rr for rr in self.released if rr.entity.user in match.users and not rr.entity.with_users]
    self.released = [rr for rr in self.released if rr not in unneeded] + _withdraw(unneeded)

  def _update_exchange_user_statuses(self, users):
    if not self.exchange.start_now:
      return
    with tables.batch_update:
      if self.exchange.already_commenced:
        for u in users:
          u['status'] = "matched"
      else:
        for u in users:
          u['status'] = "pinging" if u == self._user else "pinged"
  
  def notify_edit(self):
    anvil.server.launch_background_task(
      'notify_edit_bg',
      user=self._user,
      requests=self._requests,
      related_prev_requests=self._related_prev_requests,
    )  


def _requests_ids(requests):
  return {r.request_id for r in requests}, {r.or_group_id for r in requests}


def _relevant_request_records(requests, user, now):
  partial_request_dicts = [
    dict(start_now=r.start_now, start_dt=r.start_dt, exchange_format=r.exchange_format)
    for r in requests
  ]
  retrieved = list(repo.user_and_partially_matching_requests(user, partial_request_dicts, now, records=True))
  other_request_records = [rr for rr in retrieved if rr.user != user]
  user_prev_request_records = [rr for rr in retrieved if rr.user == user]
  requests_ids, or_group_ids = _requests_ids(requests)
  unrelated_prev_requests = Requests([
    rr.entity for rr in user_prev_request_records
    if rr.entity.request_id not in requests_ids and rr.entity.or_group_id not in or_group_ids
  ])
  related_prev_request_records = [
    rr for rr in user_prev_request_records
    if rr.entity.request_id in requests_ids or rr.entity.or_group_id in or_group_ids
  ]
  return other_request_records, related_prev_request_records, unrelated_prev_requests


def _withdraw(request_records):
  """Cancel requests, releasing any acceptances of them (and returning the records of those)"""
  released = []
  for rr in request_records:
    if rr.entity.current:
      rr.cancel()
      for acceptance_record in list(repo.acceptances_of(rr.user, records=True)):
        if acceptance_record.entity.has_same_slot(rr.entity):
          released += _release(acceptance_record, rr.entity.user)
  return released


def _release(acceptance_record, user_id):
  """Note that user_id is no longer among those accepted, leaving the acceptance open to others unless it was just for a pair"""
  request = acceptance_record.entity
  request.with_users = [u_id for u_id in request.with_users if u_id != user_id]
  if request.max_size == 2:
    acceptance_record.cancel()
  else:
    acceptance_record.save()
  return [acceptance_record]


def _prune_expired(request_records, now):
  """Cancel the expired requests, returning the records of those still current"""
  expired = [rr for rr in request_records if rr.entity.is_expired(now)]
  released = {rr.record_id: rr for rr in _withdraw(expired)}
  up_to_date_records = [released.get(rr.record_id, rr) for rr in request_records if rr not in expired]
  return [rr for rr in up_to_date_records if rr.entity.current]


def waiting_expire_dt():
  import datetime
  return sm.now() + datetime.timedelta(seconds=p.WAIT_SECONDS)


def confirm_wait(request_record):
  request_record.update_expire_dt(waiting_expire_dt())


def waiting_note(user, request):
  """Describe who else is needed for a user's now request for 3 or more ("" for a pair, for which there's only one possibility)"""
  if request.min_size < 3:
    return ""
  other_ids = {*request.with_users, *(r.user for r in repo.acceptances_of(user) if r.has_same_slot(request))}
  n_needed = max(1, request.min_size - 1 - len(other_ids)) # those who have accepted might not be open to each other
  names = h.series_str([sm.get_other_user(u_id)['first_name'] for u_id in other_ids])
  already = f"{names} is waiting too. " if other_ids else ""
  return f"{already}Waiting for {n_needed} more {'person' if n_needed == 1 else 'people'} to join..."


def now_request(user, record=False):
  current_request_records = repo.requests_by_user(user, records=True)
  for rr in current_request_records:
    if rr.entity.start_now:
      return rr if record else rr.entity
  return None


def prune_or_confirm_now_request(user):
  """Keep waiting for others to join, unless the request has already expired"""
  request_record = now_request(user, record=True)
  if request_record and not request_record.entity.is_expired(sm.now()):
    confirm_wait(request_record)
  else:
    if request_record:
      _withdraw([request_record])
    user['status'] = None


def cancel_now(user, request_id=None):
  user.update()
  if user['status'] in ["pinging", "pinged", "waiting"]: # someone joined in the meantime
    ei.leave_current_exchange(user)
    return
  request_record = repo.RequestRecord.from_id(request_id) if request_id else now_request(user, record=True)
  if request_record:
    _cancel_and_notify(user, request_record)


def cancel_request(user, request_id):
  """Cancel the user's request, or the user's acceptance of someone else's"""
  request_record = repo.RequestRecord.from_id(request_id)
  if request_record.user != user:
    request = request_record.entity
    request_record = next((
      rr for rr in repo.requests_by_user(user, records=True)
      if request.user in rr.entity.with_users and rr.entity.has_same_slot(request)
    ), None)
  if request_record:
    _cancel_and_notify(user, request_record)


def _cancel_and_notify(user, request_record):
  request = request_record.entity
  if request_record.user != user or not request.current or _is_booked(request):
    return
  released = _withdraw_in_transaction([request_record])
  if request.is_acceptance:
    _notify_acceptance(user, request, "is no longer able to join", "Your request is still open to others.")
    _notify_released(user, released)
    return
  eligible_users = all_eligible_users(request, request_record.eligibility_spec)
  other_or_group_requests = _other_or_group_requests(user, request_record)
  if other_or_group_requests:
    _notify_edit(eligible_users, user, other_or_group_requests.notify_info)
  else:
    _notify_cancel(eligible_users, user)
  _notify_released(user, released)


@tables.in_transaction
def _withdraw_in_transaction(request_records):
  return _withdraw(request_records)


def _is_booked(request):
  return any(request.request_id in e.request_ids for e in exchange_repo.current_exchanges())


def _other_or_group_requests(user, rr):
  user_prev_requests = list(repo.requests_by_user(user))
  return Requests([
    r for r in user_prev_requests
    if r.request_id != rr.entity.request_id and r.or_group_id == rr.entity.or_group_id
  ])


def _all_included_users(eligibility_spec):
  from . import groups_server as g
  user = eligibility_spec['user']
  all_eligible = set()
  if eligibility_spec['eligible_all']:
    all_eligible.update(set(c.get_connected_users(user, up_to_degree=Relationship.MAX_PAIR_ELIGIBLE_DISTANCE)))
    for group, members in g.groups_and_allowed_members(user):
      all_eligible.update(set(members)-{user})
    return all_eligible
  if eligibility_spec['eligible']:
    all_eligible.update(set(c.get_connected_users(user, up_to_degree=eligibility_spec['eligible'])))
  if eligibility_spec['eligible_starred']:
    all_eligible.update(set(repo.starred_users(user)))
  if eligibility_spec['eligible_users']:
    all_eligible.update(set(eligibility_spec['eligible_users']))
  for group in eligibility_spec['eligible_groups']:
    all_eligible.update(set(g.allowed_members_from_group_row(group, user))-{user})
  return all_eligible


def all_eligible_users(request, eligibility_spec):
  """Return users who could respond to this request on its own"""
  included_users = _all_included_users(eligibility_spec)
  rels = relationships(included_users, eligibility_spec['user'])
  return {u for u in included_users if rels[u].pair_eligible or (request.max_size >= 3 and rels[u].eligible)}


def requests_to_props(requests, user, users_accepting=None):
  """Yield a Proposal for each or_group

  `users_accepting`: dict from request_id to ids of users who have accepted that request
  """
  or_groups = [[r for r in requests if r.or_group_id == or_group_id]
                for or_group_id in {r.or_group_id for r in requests}]
  for this_or_group in or_groups:
    sm.my_assert(h.all_equal([r.elig_with_dict for r in this_or_group]), "same eligibility")
    sm.my_assert(h.all_equal([(r.user, r.min_size, r.max_size) for r in this_or_group]), "same proposer, sizes")
    times = []
    for r in sorted(this_or_group, key=lambda x: x.pref_order):
      times.append(port.ProposalTime(
        time_id=r.request_id,
        start_now=r.start_now,
        start_date = None if r.start_now else r.start_dt,
        expire_date=r.expire_dt,
        duration=r.exchange_format.duration,
        users_accepting=(users_accepting or {}).get(r.request_id),
      ))
    user2_id = this_or_group[0].user
    or_group_id = this_or_group[0].or_group_id
    yield port.Proposal(
      prop_id=or_group_id,
      user=user2_id,
      own=user2_id==user.get_id(),
      min_size=r.min_size,
      max_size=r.max_size,
      eligible_all=r.eligible_all,
      eligible=r.eligible,
      eligible_users=r.eligible_users,
      eligible_groups=r.eligible_groups,
      eligible_starred=r.eligible_starred,
      eligible_invites=r.eligible_invites,
      note=r.exchange_format.note,
      times=times
    )


def eps_to_props(exchange_prospects, user):
  user_id = user.get_id()
  for ep in exchange_prospects:
    host_request = min(ep, key=lambda r: (r.is_acceptance, r.create_dt))
    own = host_request.user == user_id
    eligibility = {} if own else dict(eligible_all=False, eligible=0, eligible_users=[], eligible_groups=[], eligible_starred=False)
    yield port.Proposal(
      prop_id=host_request.request_id,
      user=host_request.user,
      own=own,
      min_size=ep.min_size,
      max_size=ep.max_size,
      note=ep.exchange_format.note,
      times=[port.ProposalTime(
        time_id=host_request.request_id,
        start_now=ep.start_now,
        start_date=None if ep.start_now else ep.start_dt,
        expire_date=ep.expire_dt,
        duration=ep.exchange_format.duration,
        users_accepting=[r.user for r in ep if r is not host_request],
      )],
      **eligibility,
    )


def get_visible_requests_as_port_view_items(user):
  user_id = user.get_id()
  current_records = _prune_expired(list(repo.current_requests(records=True)), sm.now())
  booked = [set(e.request_ids) for e in exchange_repo.current_exchanges()]
  all_booked_ids = set().union(*booked)
  requests = [rr.entity for rr in current_records]
  own_requests = [r for r in requests if r.user == user_id and r.request_id not in all_booked_ids] # any booked are among upcomings
  accepted_groups = [
    ExchangeProspect([r, *(r2 for r2 in requests if r2.user in r.with_users and r2.has_same_slot(r))])
    for r in own_requests if r.is_acceptance
  ]
  users_accepting = {
    r.request_id: [r2.user for r2 in requests if user_id in r2.with_users and r2.has_same_slot(r)]
    for r in own_requests
  }
  port_proposals = [
    *eps_to_props(accepted_groups, user),
    *eps_to_props(joinable_groups(user, current_records, booked), user),
    *requests_to_props([r for r in own_requests if not r.is_acceptance], user, users_accepting),
  ]
  first_names = {rr.entity.user: rr.user['first_name'] for rr in current_records}
  items = port.Proposal.create_view_items(port_proposals)
  for item in items:
    item['user_names'] = {u_id: first_names[u_id] for u_id in [item['prop'].user, *item['prop_time'].users_accepting]}
  return items


def _is_already_accepted(request1, request2):
  """Whether either request was made by accepting the other"""
  return request1.has_same_slot(request2) and (request1.user in request2.with_users or request2.user in request1.with_users)


def joinable_groups(user, request_records, booked=()):
  """Return an ExchangeProspect for each group of others that this user may join (omitting those that are just part of another)"""
  user_id = user.get_id()
  own_requests = [rr.entity for rr in request_records if rr.user == user]
  others_records = [
    rr for rr in request_records
    if rr.user != user and not any(_is_already_accepted(rr.entity, own_request) for own_request in own_requests)
  ]
  if not others_records:
    return []
  eligibility = Eligibility(others_records, user)
  others_groups = open_groups([rr.entity for rr in others_records], booked, eligibility.is_allowed)
  groups = [ep for ep in others_groups if eligibility.can_join(user_id, ep)]
  return [ep for ep in groups if not any(set(ep.request_ids) < set(ep2.request_ids) for ep2 in groups)]


@sm.background_task_with_reporting
def notify_edit_bg(user, requests, related_prev_requests):
  new_all_eligible_users = _get_new_eligible_users(user, requests)
  old_all_eligible_users = _get_old_eligible_users(related_prev_requests)
  _notify_add(new_all_eligible_users - old_all_eligible_users, user, requests.notify_info)
  if requests.notify_info != related_prev_requests.notify_info:
    _notify_edit(new_all_eligible_users & old_all_eligible_users, user, requests.notify_info)
  _notify_cancel(old_all_eligible_users - new_all_eligible_users, user)


def _get_new_eligible_users(user, requests):
  try:
    (requests.user, requests.or_group_id, requests.elig_with_dict)
  except RuntimeError:
    sm.warning("notify_edit requests no common requester, or_group_id, or elig_with_dict")
  sm.my_assert(user.get_id() == requests.user, f"notify_edit: user ({user.get_id()}) should be requester ({requests.user})")
  new_eligibility_spec = repo.eligibility_spec(requests[0])
  new_all_eligible_users = all_eligible_users(requests[0], new_eligibility_spec)
  return new_all_eligible_users


def _get_old_eligible_users(related_prev_requests):
  if not related_prev_requests:
    return set()
  else:
    try:
      related_prev_requests.elig_with_dict # checks all equal
    except RuntimeError:
      sm.warning("notify_edit old requests no common elig_with_dict")
    old_r0 = related_prev_requests[0]
    old_eligibility_spec = repo.eligibility_spec(old_r0)
    return all_eligible_users(old_r0, old_eligibility_spec)


def _notify_acceptance(user, request, verb_phrase, next_step):
  """Let those whose requests were accepted know that `user` has accepted or withdrawn"""
  if request.start_now:
    return # they're already in the waiting room, where they can see who else is waiting
  for user_id in request.with_users:
    other_user = sm.get_other_user(user_id)
    n.notify_essential_bg(
      other_user, "request update",
      f"{sm.name(user, to_user=other_user)} {verb_phrase} the empathy chat you requested, "
      f"starting {n.when_str(request.start_dt, other_user)}. {next_step}",
    )


def _notify_released(user, acceptance_records):
  """Let users know if everyone whose request they had accepted is gone"""
  for rr in acceptance_records:
    if not rr.entity.start_now and rr.user != user and not rr.entity.with_users:
      next_step = " Your acceptance is still open to others, as a request of your own (which you can change or cancel)." if rr.entity.current else ""
      n.notify_essential_bg(
        rr.user, "request no longer available",
        f"{sm.name(user, to_user=rr.user)} is no longer available for the empathy chat you had accepted, "
        f"starting {n.when_str(rr.entity.start_dt, rr.user)}.{next_step}",
      )


def _notify_add(users, requester, requests_info):
  for other_user in users:
    n.notify_requests(other_user, requester, requests_info, f"empathy request", " has requested an empathy chat")


def _notify_edit(users, requester, requests_info):
  for other_user in users:
    n.notify_requests(other_user, requester, requests_info, "empathy request", " has changed their request for an empathy chat")


def _notify_cancel(users, requester):
  for other_user in users:
    n.notify_requests_cancel(other_user, requester, "empathy request")
