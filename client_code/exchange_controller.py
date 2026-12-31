import anvil.server as server
from . import glob
from . import helper as h


def join_exchange(exchange_id):
  return server.call('join_exchange', exchange_id)


def get_urls():
  return server.call_s('get_urls', ['nycnvc_feelings_needs',
                                    'doorbell_mp3',
                                    'doorbell_wav',
                                    'bowl_struck_wav',
                                   ])

  
def _slider_value_missing(value):
  return value is None


def any_slider_values_missing(them):
  return any([_slider_value_missing(o_dict['slider_value']) for o_dict in them])


def submit_slider(value):
  them = server.call('submit_slider', value)
  return them


def update_my_external(value):   
  server.call_s('update_my_external', value)

  
def jitsi_room_url(room_code, domain="8x8.vc"):
  # https://jitsi.github.io/handbook/docs/user-guide/user-guide-advanced
  base = f"https://{domain}/vpaas-magic-cookie-848c456481fc4755aeb61d02b9d9dab2/"
  return base + room_code + "#config.prejoinPageEnabled=false"


class PendingState(h.AttributeToKey):
  def __init__(self, status, request_id=None, jitsi_code="", duration=None, my_slider_value=None, jitsi_domain="8x8.vc", my_how_empathy="", waiting_note=""):
    self.status = status
    self.request_id = request_id
    self.jitsi_code = jitsi_code
    self.jitsi_domain = jitsi_domain
    self.duration = duration
    self.my_slider_value = my_slider_value
    self.my_how_empathy = ""
    self.waiting_note = waiting_note # who else is needed, if known

  @property
  def default_timer_minutes(self):
    return (self.duration - 5)/2
  
  @property 
  def jitsi_url(self):
    """Initialize or destroy embedded Jitsi Meet instance"""
    return jitsi_room_url(self.jitsi_code, self.jitsi_domain)
 
  @property
  def slider_status(self):
    return "waiting"

  def my_initial_slider_value(self):
    return 5 if _slider_value_missing(self.my_slider_value) else self.my_slider_value
  
  def start_exchange(self):
    prev_status = self.status
    state = server.call('match_commence')
    self.status = state['status']
    if self.status != prev_status:
      glob.publisher.publish("match.status", "new_status")


class ExchangeState(PendingState):
  channels = ["match.status", "match.slider", "match.messages", "match.external", "match.complete", "match.waiting_note"]
  
  def __init__(self, message_items=None, them=None, **kwargs):
    super().__init__(**kwargs)
    if them is None:
      them = [dict(slider_value=None, external=None, complete=None, name="", how_empathy="")]
    self.them = them
    self.message_items = message_items if message_items else []

  @property
  def _theirs(self):
    return {key: [o_dict[key] for o_dict in self.them] for key in self.them[0]}
  
  @property
  def other_names(self):
    return self._theirs['name']

  @property
  def slider_status(self):
    if self.status != "matched":
      return super().slider_status
    elif _slider_value_missing(self.my_slider_value):
      return None
    else:
      return "submitted" if any_slider_values_missing(self.them) else "received"
  
  def exit(self):
    if self.status in ["matched", "waiting"]:
      server.call('match_complete')
    elif self.status == "requesting":
      server.call('cancel_now', self.request_id)
    else:
      h.my_assert(self.status == "pinged", "ec.ExchangeState.exit status else")
      server.call('ping_cancel')
    for channel in self.channels:
      glob.publisher.close_channel(channel)

  def add_chat_message(self, message):
    self.message_items += [{'me': True, 'message': message, 'time_stamp': h.now()}]
    glob.publisher.publish("match.messages", "messages_update")
    new_match_state = server.call_s('add_chat_message', message=message)
    for key, value in new_match_state.items():
      setattr(self, key, value)

  @property
  def messages_plus(self):
    out = []
    self._label_my_first_message_with_name()
    out += self.message_items
    return h.add_new_day_to_message_list(out)
  
  def _label_my_first_message_with_name(self):
    for message in self.message_items:
      if message['me']:
        message['label'] = glob.name
        return

  @property
  def how_empathy_items(self):
    if self.my_how_empathy or any([o_dict['how_empathy'] for o_dict in self.them]):
      return ([(o_dict['name'], o_dict['how_empathy']) for o_dict in self.them]
              + [(f"{glob.name} (me)", self.my_how_empathy)])
    else:
      return []

  def update(self):
    state_dict = self.__dict__
    prev = ExchangeState(**state_dict)
    state_dict.update(server.call_s('update_match_form'))
    self = ExchangeState(**state_dict)
    diff_external_i = _i_of_first_diff(self._theirs['external'], prev._theirs['external'])
    diff_complete_i = _i_of_first_diff(self._theirs['complete'], prev._theirs['complete'])
    if self.status != prev.status:
      glob.publisher.publish("match.status", "new_status")
    if self.waiting_note != prev.waiting_note:
      glob.publisher.publish("match.waiting_note", "new_waiting_note")
    if (self.slider_status != prev.slider_status or self.other_names != prev.other_names):
      glob.publisher.publish("match.slider", "slider_update")
    if len(self.messages_plus) > len(prev.messages_plus) or len(self.them) != len(prev.them): # messages depend on who's here
      glob.publisher.publish("match.messages", "messages_update")
    if diff_external_i is not None:
      glob.publisher.publish("match.external", "other_external_change", content=diff_external_i)
    if diff_complete_i is not None:
      glob.publisher.publish("match.complete", "other_complete_change", content=diff_complete_i)
    if self.how_empathy_items != prev.how_empathy_items:
      glob.publisher.publish("match.update_how", "new_how_empathy")

  @staticmethod
  def initialized_state(status):
    init_dict = server.call('init_match_form')
    return ExchangeState(status=status, **init_dict)


def _i_of_first_diff(new_list, prev_list):
  """Compare bool of elements of equal-length list, returning index of first diff."""
  for i, (x, y) in enumerate(zip(new_list, prev_list)):
    if bool(x) != bool(y):
      return i
  return None
