import anvil.server
from .cluegen import Datum
from .portable import User, CANCEL_TEXT
from .groups import Group
from . import helper as h
from . import parameters as p
from datetime import datetime, timedelta
import uuid


@anvil.server.portable_class 
class ExchangeFormat(Datum):
  duration: int
  note: str


@anvil.server.portable_class
class Request:
  def __init__(
    self, request_id=None, or_group_id=None,
    user=None,
    start_dt=None, exchange_format=None, expire_dt=None,
    create_dt=None, edit_dt=None,
    min_size=2, max_size=2, with_users=None,
    eligible_all=False,
    eligible=None, eligible_users=None, eligible_groups=None, eligible_starred=None,
    eligible_invites=None,
    pref_order=None,
    current=None,
  ):
    self.request_id = request_id
    self.or_group_id = or_group_id
    self.user = user
    self.start_dt = start_dt
    self.exchange_format = exchange_format
    self.expire_dt = expire_dt
    self.create_dt = create_dt
    self.edit_dt = edit_dt
    self.min_size = min_size
    self.max_size = max_size
    self.with_users = list(with_users) if with_users else []
    self.eligible_all = eligible_all
    self.eligible = eligible if eligible else 0
    self.eligible_users = eligible_users if eligible_users else []
    self.eligible_groups = eligible_groups if eligible_groups else []
    self.eligible_starred = eligible_starred
    self.eligible_invites = eligible_invites if eligible_invites else []
    self.pref_order = pref_order
    self.current = current

  @staticmethod
  def to_accept(user_id, accepted, eligibility=None):
    """Return user's request to join those in `accepted` (an ExchangeProspect), on the same terms

    `eligibility`: who else may join (if there would still be room), as a dict of eligible_* arguments
    """
    now = h.now()
    fills_last_place = len(accepted) + 1 >= accepted.max_size
    if fills_last_place and accepted.max_size == 2:
      eligibility = dict(eligible_users=list(accepted.users))
    elif fills_last_place or not eligibility:
      eligibility = dict(eligible_all=True) # leave it to those accepted to choose any replacement
    return Request(
      or_group_id=str(uuid.uuid4()),
      user=user_id,
      start_dt=now if accepted.start_now else accepted.start_dt,
      expire_dt=now + timedelta(seconds=p.WAIT_SECONDS) if accepted.start_now else accepted.expire_dt,
      exchange_format=accepted.exchange_format,
      create_dt=now,
      edit_dt=now,
      min_size=accepted.min_size,
      max_size=accepted.max_size,
      with_users=accepted.users,
      pref_order=0,
      current=True,
      **eligibility,
    )

  @property
  def is_acceptance(self):
    """Whether this was made by accepting others' requests (rather than being a request of the user's own)"""
    return bool(self.with_users)
  
  @property
  def elig_with_dict(self):
    return {key: getattr(self, key) for key in ['with_users', 'eligible_all', 'eligible', 'eligible_users', 'eligible_groups', 'eligible_starred', 'eligible_invites']}
  
  def __repr__(self):
    return (
      f"Request({self.request_id!r}, {self.or_group_id!r}, {self.user!r}, {self.start_dt!r}, {self.exchange_format!r}, {self.expire_dt!r}, "
      f"{self.create_dt!r}, {self.edit_dt!r}, {self.min_size!r}, {self.max_size!r}, "
      f"{self.eligible_all!r}, "
      f"{self.eligible!r}, {self.eligible_users!r}, {self.eligible_groups!r}, {self.eligible_starred!r}, "
      f"{self.eligible_invites!r}, {self.pref_order!r}), {self.current!r})"
    )
  
  def __str__(self):
    return (
      f"Request({self.request_id!s}, {self.or_group_id!s}, {self.user!s}, {self.start_dt!s}, {self.exchange_format!s}, {self.expire_dt!s}, "
      f"{self.create_dt!s}, {self.edit_dt!s}, {self.min_size!s}, {self.max_size!s}, "
      f"{self.eligible_all!s}, "
      f"{self.eligible!s}, {self.eligible_users!s}, {self.eligible_groups!s}, {self.eligible_starred!s}, "
      f"{self.eligible_invites!s}, {self.pref_order!s}), {self.current!s})"
    )
  
  @property
  def start_now(self):
    return self.start_dt < self.expire_dt
  
  @property
  def end_dt(self):
    return self.start_dt + timedelta(minutes=self.exchange_format.duration)

  @property
  def cancel_text(self):
    cancel_buffer = round((self.start_dt-self.expire_dt).total_seconds()/60)
    return CANCEL_TEXT.get(cancel_buffer)
  
  def is_expired(self, now):
    return self.expire_dt < now
  
  def has_conflict(self, non_or_requests):
    # keep in sync with requests.have_no_conflicts
    for other in non_or_requests:
      if self.start_dt < other.end_dt and other.start_dt < self.end_dt:
        return True
    return False

  def has_same_slot(self, other):
    return (
      self.exchange_format == other.exchange_format
      and (self.start_dt == other.start_dt or (self.start_now and other.start_now))
    )


@anvil.server.portable_class 
class Requests:
  def __init__(self, requests):
    self.requests = tuple(sorted(requests, key=lambda x: x.pref_order))

  def __len__(self):
    return len(self.requests)

  def __getitem__(self, index):
    return self.requests[index]

  def __bool__(self):
    return bool(self.requests)
  
  @property
  def notify_info(self):
    if not self.requests:
      return {}
    return dict(
      start_now=self.start_now,
      times=[r.start_dt for r in self.requests],
      duration=self.exchange_format.duration,
      note=self.exchange_format.note,
      cancel_text=self._cancel_text,
      expire_dt=self._expire_dt,
    )

  def _attribute(self, attr_name):
    if not self.requests:
      return None
    attr0 = getattr(self.requests[0], attr_name)
    for r in self.requests[1:]:
      if getattr(r, attr_name) != attr0:
        raise RuntimeError("Requests have differing {attr_name}'s")
    return attr0
  
  @property
  def user(self):
    return self._attribute('user')
  
  @property
  def or_group_id(self):
    return self._attribute('or_group_id')

  @property
  def start_now(self):
    out = self._attribute('start_now')
    h.my_assert(not (out and len(self)>1), "multiple start_now requests?")
    return out

  @property
  def _cancel_text(self):
    try:
      return self._attribute('cancel_text')
    except RuntimeError as err:
      return None

  @property
  def _expire_dt(self):
    try:
      return self._attribute('expire_dt')
    except RuntimeError as err:
      return None
      
  @property
  def exchange_format(self):
    return self._attribute('exchange_format')

  @property
  def elig_with_dict(self):
    return self._attribute('elig_with_dict')

  @property
  def request_ids(self):
    return tuple((r.request_id for r in self))


@anvil.server.portable_class 
class ExchangeProspect:
  """Requests (from different users) which could together make an exchange"""
  def __init__(self, requests):
    self.requests = tuple(requests)
    if not self.requests or not all(isinstance(r, Request) for r in self.requests):
      raise ValueError("Input 'requests' must contain at least one Request")

  def __eq__(self, other):
    return isinstance(other, ExchangeProspect) and set(self.requests) == set(other.requests)
  
  def __repr__(self):
    return f"ExchangeProspect(requests=({', '.join(repr(r) for r in self.requests)}))"

  def __str__(self):
    return f"{{{', '.join(str(r) for r in self.requests)}}}"
  
  def __len__(self):
    return len(self.requests)

  def __getitem__(self, index):
    return self.requests[index]

  def my_request(self, user_id):
    return next((r for r in self if r.user==user_id))

  def their_requests(self, user_id):
    return Requests([r for r in self if r.user != user_id])
  
  @property
  def missing_users(self):
    """Those someone has accepted who aren't in this group"""
    return {u for r in self for u in r.with_users} - set(self.users)

  @property
  def is_with_users_satisfied(self):
    return not self.missing_users
  
  @property
  def min_size(self):
    return max([r.min_size for r in self.requests])

  @property
  def max_size(self):
    return min([r.max_size for r in self.requests])

  @property
  def has_enough(self):
    return len(self) >= self.min_size and self.is_with_users_satisfied

  @property
  def is_full(self):
    return len(self) >= self.max_size
  
  @property
  def users(self):
    return tuple((r.user for r in self))

  @property
  def request_ids(self):
    return tuple((r.request_id for r in self))

  @property
  def expire_dt(self):
    return min([r.expire_dt for r in self.requests])
  
  @property
  def _rep_request(self):
    return self.requests[0]
  
  @property
  def exchange_format(self):
    return self._rep_request.exchange_format

  @property
  def start_dt(self):
    return min([r.start_dt for r in self.requests])

  @property
  def end_dt(self):
    return self.start_dt + timedelta(minutes=self.exchange_format.duration)
  
  @property
  def start_now(self):
    return self._rep_request.start_now

  @property
  def create_dt(self):
    return max([r.create_dt for r in self.requests])    


def have_conflicts(requests):
  # keep in sync with portable.Proposal.has_conflict
  or_groups = [[r for r in requests if r.or_group_id == or_group_id]
               for or_group_id in {r.or_group_id for r in requests}]
  for i, this_or_group in enumerate(or_groups):
    remaining_non_or_requests = [r for or_group in or_groups[i+1:] for r in or_group]
    for r in this_or_group:
      if r.has_conflict(remaining_non_or_requests):
        return True
  return False


def prop_to_requests(port_prop, with_users=None, create_dt=None, edit_dt=None, current=True, user_id=None):
  now = h.now()
  or_group_id = port_prop.prop_id if port_prop.prop_id else str(uuid.uuid4())
  for i, port_time in enumerate(port_prop.times):
    start_dt = port_time.start_date
    expire_dt = port_time.expire_date
    if port_time.start_now:
      start_dt = now
      expire_dt = now + timedelta(seconds=p.WAIT_SECONDS)
    yield Request(request_id=port_time.time_id,
                  or_group_id=or_group_id,                  
                  user=port_prop.user if port_prop.user else user_id,
                  start_dt=start_dt,
                  expire_dt=expire_dt,
                  exchange_format=ExchangeFormat(port_time.duration, port_prop.note),
                  create_dt=create_dt if create_dt else now,
                  edit_dt=edit_dt if edit_dt else now,
                  min_size=port_prop.min_size,
                  max_size=port_prop.max_size,
                  with_users=with_users if with_users else [],
                  eligible_all=port_prop.eligible_all,
                  eligible=port_prop.eligible,
                  eligible_users=port_prop.eligible_users,
                  eligible_groups=port_prop.eligible_groups,
                  eligible_starred=port_prop.eligible_starred,
                  eligible_invites=port_prop.eligible_invites,
                  pref_order=i,
                  current=current,
                 )
