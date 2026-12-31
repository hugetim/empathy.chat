import anvil.tables as tables
import anvil.tables.query as q
from anvil.tables import app_tables
from .exchanges import Exchange
from .requests import ExchangeFormat
from . import server_misc as sm
from .request_gateway import get_exchange_format_row, RequestRecord, get_user_row_by_id, get_request_row_by_id, row_to_exchange_format


def add_chat(from_user, message, now, users):
  to_users = set(users) - set([from_user])
  if len(to_users) > 1:
    raise NotImplementedError("text chat for more than 2 participants not yet supported")
  to_user = to_users.pop()
  app_tables.messages.add_row(from_user=from_user,
                              to_user=to_user,
                              message=message,
                              time_stamp=now)


def add_exchange_message(from_user, message, now, exchange_record):
  app_tables.exchange_messages.add_row(user=from_user,
                                       exchange=exchange_record._row,
                                       message=message,
                                       time_stamp=now)


def get_exchange_messages(exchange_record, user):
  chat_rows = app_tables.exchange_messages.search(tables.order_by("time_stamp", ascending=True), q.fetch_only('user', 'message', 'time_stamp'), exchange=exchange_record._row)
  return [dict(from_user=chat_row['user'], message=chat_row['message'], time_stamp=chat_row['time_stamp']) for chat_row in chat_rows]


basic_participants_fields = ['entered_dt', 'complete_dt', 'appearances', 'late_notified', 'slider_value', 'video_external']
participants_fetch = q.fetch_only(*basic_participants_fields, user=q.fetch_only('first_name'), request=q.fetch_only('current', 'min_size', 'max_size'))
basic_exchange_fields = ['room_code', 'start_dt', 'current', 'start_now', 'exchange_format']
exchanges_fetch = q.fetch_only(*basic_exchange_fields,
                               users=q.fetch_only('first_name'),
                               participants=participants_fetch,
                              )


def exchanges_by_user(user, records=False):
  for exchange_row in app_tables.exchanges.search(exchanges_fetch, users=[user], current=True):
    yield ExchangeRecord.from_row(exchange_row) if records else _row_to_exchange(exchange_row)


def exchanges_by_user_starting_prior_to(user, cutoff_dt, records=False):
  rows = app_tables.exchanges.search(exchanges_fetch, users=[user], start_dt=q.less_than(cutoff_dt), current=True)
  for exchange_row in rows:
    yield ExchangeRecord.from_row(exchange_row) if records else _row_to_exchange(exchange_row)


def exchanges_starting_prior_to(cutoff_dt, records=False):
  for exchange_row in app_tables.exchanges.search(exchanges_fetch, start_dt=q.less_than(cutoff_dt), current=True):
    yield ExchangeRecord.from_row(exchange_row) if records else _row_to_exchange(exchange_row)


def current_exchanges(records=False):
  for exchange_row in app_tables.exchanges.search(exchanges_fetch, current=True):
    yield ExchangeRecord.from_row(exchange_row) if records else _row_to_exchange(exchange_row)


class ExchangeRecord(sm.SimpleRecord):
  _table_name = 'exchanges'
  _participant_rows = []

  @staticmethod
  def _row_to_entity(row):
    return _row_to_exchange(row)
  
  @staticmethod
  def _entity_to_fields(entity):
    return _exchange_to_fields(entity)

  def _update_participants(self):
    p_records = [ParticipantRecord(p, record_id=p.get('participant_id')) for p in self.entity.participants]
    if len(p_records) > 1 and not any((p['appearances'] for p in self.entity.participants)):
      ParticipantRecord.batch_save_simple_records(p_records)
    else:
      for p_record in p_records:
        p_record.save()
    self._participant_rows = []
    for p_record in p_records:
      self._participant_rows.append(p_record._row)
  
  def _add(self):
    self.__row = self._table.add_row(participants=self._participant_rows, **self._entity_to_fields(self.entity))
    self._row_id = self.__row.get_id()
  
  def _update(self):
    self._row.update(participants=self._participant_rows, **self._entity_to_fields(self.entity))
  
  def save(self):
    self._update_participants()
    if self._row_id is None:
      self._add()
    else:
      self._update()

  @property
  def users(self):
    if self._row_id:
      return self._row['users']
    else:
      return [get_user_row_by_id(p['user_id']) for p in self.entity.participants]

  @property
  def request_records(self):
    return [RequestRecord.from_id(r_id) for r_id in self.entity.request_ids]

  def close_requests(self):
    """Stop anyone else from joining"""
    for rr in self.request_records:
      rr.close()

  def commence(self):
    """Put everyone in the chat"""
    self.close_requests()
    for participant in self.entity.participants:
      participant['entered_dt'] = sm.now()
    self.save()
    users = self.users
    with tables.batch_update:
      for user in users:
        user['status'] = "matched"
  
  @tables.in_transaction(relaxed=True)
  def end_in_transaction(self):
    self.end()
  
  def end(self):
    print(f"Ending {self.entity.room_code} exchange")
    users_to_reset = [get_user_row_by_id(u_id) for u_id in self.entity.user_ids_with_status]
    self.close_requests()
    if self._row_id:
      _row = self._row
    with tables.batch_update:
      for u in users_to_reset:
        u['status'] = None
      if self._row_id:
        _row['current'] = False
    self.entity.current = False


def _row_to_exchange(row):
  exchange_format = row_to_exchange_format(row['exchange_format'])
  kwargs = dict(exchange_format=exchange_format)
  kwargs['exchange_id'] = row.get_id()
  kwargs['participants'] = [_row_to_participant(participant_row)
                            for participant_row in row['participants']]
  simple_keys = [
    'room_code',
    'start_dt',
    'start_now',
    'current',
  ]
  for key in simple_keys:
    kwargs[key] = row[key]
  return Exchange(**kwargs)

  
def _exchange_to_fields(exchange):
  # participants handled separately
  exchange_format = get_exchange_format_row(exchange.exchange_format)
  out = dict(exchange_format=exchange_format)
  out['users'] = [get_user_row_by_id(p['user_id']) for p in exchange.participants]
  simple_keys = [
    'room_code',
    'start_dt',
    'start_now',
    'current',
  ]
  for key in simple_keys:
    out[key] = getattr(exchange, key)
  return out


class ParticipantRecord(sm.SimpleRecord):
  _table_name = 'participants'

  @staticmethod
  def _row_to_entity(row):
    return _row_to_participant(row)
  
  @staticmethod
  def _entity_to_fields(entity):
    return _participant_to_fields(entity)

  def _update_appearances(self):
    appearance_rows = []
    for a in self.entity.get('appearances', []):
      a_record = AppearanceRecord(a, record_id=a.get('appearance_id'))
      a_record.save()
      appearance_rows.append(a_record._row)
    self._row['appearances'] = appearance_rows

  def save(self):
    if self._row_id is None:
      self._add()
    else:
      self._update()
    self._update_appearances()


def _row_to_participant(participant_row):
  participant = dict(participant_row)
  participant['participant_id'] = participant_row.get_id()
  participant['user_id'] = participant.pop('user').get_id()
  request_row = participant.pop('request')
  participant.update(request_id=request_row.get_id(), min_size=request_row['min_size'], max_size=request_row['max_size'])
  participant['appearances'] = [_row_to_appearance(a)
                                for a in participant.pop('appearances')]
  return participant


def _participant_to_fields(participant):
  fields = participant.copy()
  if fields.get('appearances'):
    fields.pop('appearances') # appearances handled separately
  for key in ['participant_id', 'min_size', 'max_size']: # sizes belong to the request
    fields.pop(key, None)
  fields['user'] = get_user_row_by_id(fields.pop('user_id'))
  fields['request'] = get_request_row_by_id(fields.pop('request_id'))
  sm.my_assert(fields['request'] is not None, "Can't save exchange/participant for an unsaved request.")
  return fields
  

class AppearanceRecord(sm.SimpleRecord):
  _table_name = 'appearances'

  @staticmethod
  def _row_to_entity(row):
    return _row_to_appearance(row)
  
  @staticmethod
  def _entity_to_fields(entity):
    return _appearance_to_fields(entity)


def _row_to_appearance(appearance_row):
  return dict(appearance_id=appearance_row.get_id(), **dict(appearance_row))


def _appearance_to_fields(appearance):
  fields = appearance.copy()
  fields.pop('appearance_id', None)
  return fields
  
