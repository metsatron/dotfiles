;; User profile manifests
;; Tangling target: =all/.config/guix/manifests/core.scm= and friends.

;; [[file:../../../../guix.org::*User profile manifests][User profile manifests:1]]
(specifications->manifest
 '(
   "git" "htop" "ripgrep" "fd" "jq" "direnv" "btop"
   "maak" "guile"
   "python" "node"
   "glibc-locales"   ; for UTF-8 locales
   "nss-certs"       ; TLS certs for HTTPS
   "emacs"           ; or "emacs-pgtk" if you prefer pgtk
   "emacs-vterm"     ; native vterm module for Emacs
   "libvterm"
   "neovim"
   "lsd" "ranger"
   "fzf" "emacs-fzf" "fzf-tab"
   "zsh" "zsh-syntax-highlighting" "zsh-completions" "zsh-autopair" "zsh-vi-mode"
   "zsh-autosuggestions" "zsh-history-substring-search" 
   "python-numpy" "python-sympy" "python-coloredlogs" "python-humanfriendly"
   "python-send2trash" "python-websockets" "python-unidecode" "python-wheel"
   "moreutils"
   "pandoc"
   "flatpak"
   "cargo"
   "python-pip"
   "gimp"
   "appmenu-gtk-module"
   "mgba"
   "keepassxc"
   "picard"
   "corectrl"
;; "cdemu-client" "cdemu-daemon"
   ))
;; User profile manifests:1 ends here
