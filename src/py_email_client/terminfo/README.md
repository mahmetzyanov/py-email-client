# Fallback terminfo entries

A small compiled terminfo database for common terminals. It is used only when
neither the operating system nor the running Python provides an entry for the
requested `TERM` (for example on minimal systems or older uv-managed Python
builds).

Entries included:

- `xterm-256color`, `xterm`
- `gnome-256color`, `gnome`
- `screen-256color`, `screen`
- `tmux-256color`
- `rxvt-256color`
- `vte-256color`
- `linux`
- `vt100`
- `ansi`

The files come from the ncurses terminfo database (Alpine's
`ncurses-terminfo-base` package) and are distributed under the ncurses license
in [COPYING](COPYING).
