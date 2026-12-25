# Family and guest

SiOS can keep several people on one PC.

## Profiles
Say or type "add my son Leo". Each person gets a Unix account (`sios-<name>`) and a private home with Documents, a personal model, "the usual", and a privacy receipt.

Isolation uses separate Unix users rather than systemd-homed, because systemd-homed is not installed and home mode 700 is enforced by the kernel.

## Switching
"it's Leo" asks for the PIN or password. A wrong PIN leaves the active profile unchanged. Voice similarity is not authentication.

After the PIN is accepted, SiOS starts a seat process as that Unix user. systemd is not the init system on the development machine, so this is a dedicated `sudo -u` seat rather than `systemd --user`. The shell, files, apps and personal model of that seat run under the profile UID. The previous seat is stopped with SIGSTOP.

## PINs
If chat creates a profile without a PIN, SiOS generates a 6-digit PIN and shows it once. The owner can set it later, including from the phone companion chat: "set Leo's PIN to 8642". PINs are stored with scrypt. Five wrong attempts lock the profile for 5 minutes.

## Guest
"guest mode" or the Guest button starts a fresh `sios-guest` session. "end guest" removes the account and home.

## Kids
Install and purchase requests go to the parent's phone approval queue. The child hears "I asked your dad". Screen time can be set by chat, for example "screen time 20 minutes for Leo".

Safe browsing is enforced per kid UID. nftables redirects that UID's DNS to a local filtering resolver and blocks DNS-over-TLS and DoH to known resolvers. Other users are not redirected.
