"""Work out which requests can go together, and who is allowed to join whom"""
from . import connections as c
from .relationship import Relationship
from .requests import ExchangeProspect


def potential_matches(new_requests, other_requests, booked=(), is_allowed=None):
  """Return every ExchangeProspect that includes one of `new_requests` (whether or not it has enough people yet)

  `booked`: sets of request ids, each set belonging to an exchange that is already scheduled
  """
  units = _units(other_requests, booked)
  eps = [ep for new_request in new_requests for ep in _extensions([new_request], units)]
  return [ep for ep in eps if is_allowed is None or is_allowed(ep)]


def open_groups(requests, booked=(), is_allowed=None, joining_user_id=None):
  """Return every ExchangeProspect that can be made from `requests` (having all their with_users, counting anyone joining)"""
  units = _units(requests, booked)
  eps = []
  for i, unit in enumerate(units):
    eps.append(ExchangeProspect(unit))
    eps.extend(_extensions(unit, units[i+1:]))
  return [ep for ep in eps if ep.missing_users <= {joining_user_id} and (is_allowed is None or is_allowed(ep))]


def selected_exchange(exchange_prospects):
  """Return the best of those which have enough people: earliest, then largest, then first requested (or None)"""
  has_enough = [ep for ep in exchange_prospects if ep.has_enough]
  return min(has_enough, key=lambda ep: (ep.start_dt, -len(ep), ep.create_dt), default=None)


def _units(requests, booked):
  """Split requests into lists that can only be matched as a whole

  That is, the requests of a scheduled exchange stay together, and so do an acceptance and what it accepted.
  """
  request_ids = {r.request_id for r in requests}
  complete = [ids for ids in map(set, booked) if ids <= request_ids]
  closed_ids = {r_id for ids in map(set, booked) if not ids <= request_ids for r_id in ids}
  units = []
  for request in requests:
    if request.request_id in closed_ids:
      continue
    tied_units = [unit for unit in units if any(_are_tied(request, r, complete) for r in unit)]
    units = [unit for unit in units if unit not in tied_units]
    units.append([r for unit in tied_units for r in unit] + [request])
  return units


def _are_tied(request1, request2, booked):
  is_accepted = request1.user in request2.with_users or request2.user in request1.with_users
  return (
    (is_accepted and request1.has_same_slot(request2))
    or any(request1.request_id in ids and request2.request_id in ids for ids in booked)
  )


def _extensions(base, units):
  """Return the ExchangeProspects made by adding one or more of `units` to the `base` requests"""
  groups = [list(base)]
  for unit in units:
    groups.extend([group + unit for group in groups if _fit_together(group + unit)])
  return [ExchangeProspect(group) for group in groups[1:]]


def _fit_together(requests):
  max_size = min(r.max_size for r in requests)
  return (
    all(requests[0].has_same_slot(r) for r in requests[1:])
    and len({r.user for r in requests}) == len(requests)
    and len(requests) <= max_size
    and max(r.min_size for r in requests) <= max_size
  )


class Eligibility:
  """Judges who may join whom, looking up each user's relationships only once"""
  def __init__(self, request_records, user=None, user_requests=(), users=()):
    from . import request_gateway as repo
    self._specs = {id(rr.entity): rr.eligibility_spec for rr in request_records}
    self._specs.update({id(r): repo.eligibility_spec(r, user) for r in user_requests})
    self._users = {rr.entity.user: rr.user for rr in request_records}
    self._users.update({u.get_id(): u for u in [*users, *([user] if user else [])]})
    self._rels = {}

  def is_allowed(self, ep):
    """Whether everyone's request in `ep` is open to everyone else in it"""
    return all(self._is_open_to(r, user_id, ep.users, ep.max_size) for r in ep for user_id in ep.users if user_id != r.user)

  def can_join(self, user_id, ep):
    """Whether everyone's request in `ep` is open to this additional user"""
    return not ep.is_full and all(self._is_open_to(r, user_id, (*ep.users, user_id), ep.max_size) for r in ep)

  def are_linked(self, user_ids, max_size):
    """Whether these users are close enough to each other to meet, regardless of what they requested"""
    return all(self._rel(u1, u2, user_ids, max_size) for u1 in user_ids for u2 in user_ids if u1 != u2)

  def _is_open_to(self, request, user_id, group_user_ids, max_size):
    rel = self._rel(request.user, user_id, group_user_ids, max_size)
    return bool(rel) and (
      user_id in request.with_users or is_included(self._specs[id(request)], self._users[user_id], rel.distance)
    )

  def _rel(self, user1_id, user2_id, group_user_ids, max_size):
    """Return users' relationship within the group if it's close enough for them to meet there, else None

    In a group with room for 3 or more, people can be linked through someone else in the group who is pair-eligible with one of them.
    """
    rel = self._direct_rel(user1_id, user2_id)
    if max_size >= 3 and not rel.pair_eligible:
      links = [
        (self._direct_rel(user1_id, link_id), self._direct_rel(link_id, user2_id))
        for link_id in group_user_ids if link_id not in (user1_id, user2_id)
      ]
      distances = [r1.distance + r2.distance for r1, r2 in links if r1.pair_eligible or r2.pair_eligible]
      rel = rel.update_distance(min([rel.distance, *distances]))
    return rel if (rel.pair_eligible or (max_size >= 3 and rel.eligible)) else None

  def _direct_rel(self, user1_id, user2_id):
    if user1_id not in self._rels:
      user1 = self._users[user1_id]
      rels = relationships([u for u in self._users.values() if u != user1], user1)
      self._rels[user1_id] = {u.get_id(): rel for u, rel in rels.items()}
    return self._rels[user1_id][user2_id]


def relationships(other_users, user):
  from . import groups_server as g
  distances = c.distances(other_users, user)
  group_relationships = g.group_relationships(other_users, user)
  return {u: Relationship(distance=distances[u],
                          min_trust_level=min(user['trust_level'], u['trust_level']),
                          **group_relationships[u],
                         )
          for u in other_users}


def is_included(eligibility_spec, other_user, distance=None):
  from . import groups_server as g
  from . import request_gateway as repo
  if eligibility_spec['eligible_all']:
    return True
  if other_user in eligibility_spec['eligible_users']:
    return True
  if (eligibility_spec['eligible_starred'] and repo.star_row(other_user, eligibility_spec['user'])):
    return True
  for group in eligibility_spec['eligible_groups']:
    if other_user in g.allowed_members_from_group_row(group, eligibility_spec['user']):
      return True
  if eligibility_spec['eligible'] and distance is None:
    distance = c.distance(eligibility_spec['user'], other_user)
  if eligibility_spec['eligible'] and distance <= eligibility_spec['eligible']:
    return True
  return False
