---- MODULE MediaPlayerProps ----
EXTENDS MediaPlayer
EventuallyPlays == <>(playback = "Playing")
QuietWhenStopped == []NeverLoudWhenStopped
StaysTyped == []TypeOK
====
