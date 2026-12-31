# Adapted from the "SliderDemo" Anvil app, licensed under the Apache License 2.0
# (http://www.apache.org/licenses/LICENSE-2.0)
from ._anvil_designer import EmpathySliderTemplate
from anvil import *

class EmpathySlider(EmpathySliderTemplate):
  def __init__(self, **properties):
    # Set Form properties and Data Bindings.
    self._shown = False
    self._disabled = False
    self.init_components(**properties)
    
  @property
  def value(self):
    return self._value
  
  @value.setter
  def value(self, value):
    self._value = value
    self.update()
    
  @property
  def minval(self):
    return self._minval
  
  @minval.setter
  def minval(self, value):
    self._minval = value
    self.update()
    
  @property
  def maxval(self):
    return self._maxval
  
  @maxval.setter
  def maxval(self, value):
    self._maxval = value
    self.update()
    
  @property
  def step(self):
    return self._step
  
  @step.setter
  def step(self, value):
    self._step = value
    self.update()

  @property
  def is_visible(self):
    return self.visible
  
  @is_visible.setter
  def is_visible(self, value):
    self.visible = value
    
  @property
  def enabled(self):
    return not self._disabled
  
  @enabled.setter
  def enabled(self, value):
    self._disabled = not value
    self.update()

  def scroll_into_view(self):
    self.call_js('scrollSliderIntoView')
    
  def slider_change(self, value, **event_args):
    self._value = float(value)
    self.raise_event("change", level=self.value)
  
  def update(self):
    if self._shown: 
      self.call_js('set_behavior', self.value, self.minval, self.maxval, self.step)
      self.call_js('set_disabled', self._disabled)
  
  def form_show(self, **event_args):
    """This method is called when the HTML panel is shown on the screen"""  
    if not self._shown:
      array=self.labels
      minval=self.minval
      maxval=self.maxval
      step=self.step
      value=self.value
      self.call_js('set_tick_labels', self, array, minval, maxval, step, value)
    
    self._shown = True
    self.update()
