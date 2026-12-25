# Family and guest

SiOS can keep several people on one PC.

## Profiles
Say or type "add my son Leo". Each person gets a Unix account (`sios-<name>`) and a private home with Documents, a personal model, "the usual", and a privacy receipt.

Isolation uses separate Unix users rather than systemd-homed, because systemd-homed is not installed and home mode 700 is enforced by the kernel.

## Switching
"it's Leo" asks for the PIN or password. A wrong PIN leaves the active profile unchanged. Voice similarity is not authentication.

## Guest
"guest mode" or the Guest button starts a fresh `sios-guest` session. "end guest" removes the account and home. The proof checks that the guest file, home, and user are gone.

## Kids
Install and purchase requests go to the parent's phone approval queue. The child hears "I asked your dad". Screen time can be set by chat, for example "screen time 20 minutes for Leo". Safe browsing is a local DNS filter that answers blocked names with NXDOMAIN and does not keep a browsing history.
