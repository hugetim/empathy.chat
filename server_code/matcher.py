import anvil.server
import anvil.tables as tables
from . import parameters as p
from . import notifies as n
from . import accounts
from . import server_misc as sm
from . import exchange_interactor as ei
from . import request_interactor as ri
from .exceptions import InvalidRequestError
from .requests import Requests, prop_to_requests
from .server_misc import authenticated_callable
from anvil_extras.server_utils import timed
from anvil_extras.logging import TimerLogger


@authenticated_callable
def init(time_zone):
  """Runs upon initializing app
  
  Side effects: prunes old proposals/matches,
                updates expire_date if currently requesting/ping
                clears cached session['state']
  """
  user = anvil.users.get_user()
  anvil.server.session['state'] = None
  return _init(time_zone, user)


@timed
def _init(time_zone, user):
  from . import network_interactor as ni
  if not user['confirmed_email']:
    user['confirmed_email'] = True # because login (either Google or via password reset email) required to get here
  trust_level = accounts.initialize_session(time_zone, user)
  result = {}
  result['init_dict'] = _init_matcher(user, trust_level)
  propagate_update_needed(user)
  result['out'] = ni.init_cache(user)
  return result


def _init_matcher(user, trust_level):
  _init_user_status(user)
  state = _get_state(user)
  return {'trust_level': trust_level,
          'test_mode': trust_level >= sm.TEST_TRUST_LEVEL,
          'name': user['first_name'],
          'state': state,
          'default_request': user['default_request'],
         }


@tables.in_transaction
def _init_user_status(user):
  with TimerLogger("  _init_user_status", format="{name}: {elapsed:6.3f} s | {msg}") as timer:
    ei.prune_no_show_exchanges()
    timer.check("prune_no_show_exchanges")
    status = user['status']
    if status == "pinged":
      ei.confirm_ready(user)
    # if partial_state['status'] == 'pinging' and partial_state['seconds_left'] <= 0:
    #   _cancel_other(user)
    if status == "requesting":
      ri.prune_or_confirm_now_request(user)


@tables.in_transaction(relaxed=True)
def _get_proposals_upcomings(user):
  print("                      _get_proposals_upcomings")
  proposals = ri.get_visible_requests_as_port_view_items(user)
  upcomings = _get_upcomings(user)
  return proposals, upcomings


def propagate_update_needed(user=None):
  from anvil.tables import app_tables
  import anvil.tables.query as q
  all_users = app_tables.users.search(q.fetch_only('update_needed'), update_needed=False)
  with tables.batch_update:
    for u in all_users:
      if u != user:
        u['update_needed'] = True

      
@authenticated_callable
def get_state(user_id="", force_refresh=False, from_wait_form=False):
  user = sm.get_acting_user(user_id)
  # if from_wait_form:
  #   pinging_rr = ri.now_request(user, record=True)
  #   if pinging_rr:
  #     ri.confirm_wait(pinging_rr)
  saved_state = anvil.server.session.get('state')
  if user['update_needed'] or not saved_state or force_refresh:
    _get_state(user)
  return anvil.server.session['state']


def _get_state(user, partial_state_if_known=None):
  """Returns state dict
  
  Side effects: prune proposals when status in [None]
  """
  with TimerLogger("          _get_state", format="{name}: {elapsed:6.3f} s | {msg}") as timer:
    state = partial_state_if_known if partial_state_if_known else get_partial_state(user)
    timer.check("get_partial_state")
    if state['status']:
      state['proposals'], state['upcomings'] = ([], [])
      state['prompts'] = []
    else:
      state['proposals'], state['upcomings'] = _get_proposals_upcomings(user)
      timer.check("_get_proposals_upcomings")
      state['prompts'] = sm.get_prompts(user)
      timer.check("get_prompts")
    if anvil.server.context.client.type == 'browser':
      anvil.server.session['state'] = state
      user['update_needed'] = False
    return state
  

def get_partial_state(user):
  """Returns status dict (only 'status')"""
  user.update()
  status = user['status']
  return {'status': status, 
         }


def _get_upcomings(user):
  """Return list of user's upcoming matches"""
  return ei.upcoming_match_dicts(user)


@authenticated_callable
def accept_proposal(request_id, user_id="", users_accepting=(), port_prop=None):
  """Accept a request, along with those of `users_accepting` (ids of any others who have already accepted it)
  
  `port_prop`: if there would be room for someone else, a Proposal specifying who may join
  Side effects: Add request; match if appropriate; notify
  """
  print(f"accept_proposal, {request_id}, {user_id}")
  user = sm.get_acting_user(user_id)
  eligibility = {
    key: getattr(port_prop, key)
    for key in ['eligible_all', 'eligible', 'eligible_users', 'eligible_groups', 'eligible_starred']
  } if port_prop else None
  notice = ""
  try:
    ri.accept_request(user, request_id, users_accepting, eligibility)
  except InvalidRequestError as err:
    notice = err.args[0]
  propagate_update_needed(user)
  return {**_get_state(user), 'notice': notice}


@authenticated_callable
def add_proposal(port_prop, invite_link_key="", user_id=""):
  """Return state, prop_id (None if cancelled or matching with another proposal)
  
  Side effects: Update proposal tables with additions, if valid; match if appropriate; notify
  """
  print(f"add_proposal, {user_id}")
  user = sm.get_acting_user(user_id)
  accounts.update_default_request(port_prop, user)
  requests = Requests(prop_to_requests(port_prop, user_id=user.get_id()))
  prop_id = ri.add_requests(user, requests, invite_link_key)
  propagate_update_needed(user)
  return _get_state(user), prop_id
  

@authenticated_callable
def edit_proposal(port_prop, user_id=""):
  """Return state, prop_id (None if cancelled or matching with another proposal)
  
  Side effects: Update proposal tables with revision, if valid; match if appropriate; notify
  """
  print(f"edit_proposal, {user_id}")
  user = sm.get_acting_user(user_id)
  accounts.update_default_request(port_prop, user)
  requests = Requests(prop_to_requests(port_prop, user_id=user.get_id()))
  prop_id = ri.edit_requests(user, requests)
  propagate_update_needed(user)
  return _get_state(user), prop_id

  
@authenticated_callable
def cancel_time(request_id, user_id=""):
  """Remove proptime"""
  print(f"cancel_time, {request_id}, {user_id}")
  user = sm.get_acting_user(user_id)
  ri.cancel_request(user, request_id)
  propagate_update_needed(user)
  return _get_state(user)


@authenticated_callable
def cancel_now(request_id=None, user_id=""):
  """Cancel now request (including accept)"""
  print(f"cancel_now, {request_id}, {user_id}")
  user = sm.get_acting_user(user_id)
  ri.cancel_now(user, request_id)
  propagate_update_needed()
  return _get_state(user)


@authenticated_callable
def ping_cancel(user_id=""):
  """Cancel now request (including accept)"""
  print(f"ping_cancel, {user_id}")
  user = sm.get_acting_user(user_id)
  ei.leave_current_exchange(user)
  propagate_update_needed()
  return _get_state(user)


@authenticated_callable
def match_commence(request_id=None, user_id=""):
  """
  Confirm that pinged user is ready, starting the chat if everyone else is.
  Should not cause error if already commenced
  """
  print(f"match_commence, {request_id}, {user_id}")
  user = sm.get_acting_user(user_id)
  ei.confirm_ready_in_transaction(user)
  propagate_update_needed(user)
  return _get_state(user)
