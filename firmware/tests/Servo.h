#pragma once
// Host-only pulse recorder, not physical servo feedback.
struct Servo {
  inline static int pulses[20]{};
  int pin=-1, pulse=1500;
  int attach(int p,int,int){pin=p;pulses[p]=pulse;return p;}
  void writeMicroseconds(int value){pulse=value;if(pin>=0)pulses[pin]=value;}
};
