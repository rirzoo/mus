# Sourced by the wrappers and by nested bash: are we part of a running Mus script, or of some other program?
# Yes only if every process between us and the script is a shell or a tool that just runs commands (find, xargs...).
# So make, npm, an editor or a terminal started from the script get the real commands. Builtins only: this runs often.
_mus_inside() {
    [ -n "$MUS_SID" ] || return 1
    _p=$$
    while :; do
        { read -r _st <"/proc/$_p/stat"; } 2>/dev/null || return 1
        _c=${_st#*\(}; _c=${_c%)*}
        _r=${_st##*) }; _r=${_r#* }; _pp=${_r%% *}; _r=${_r#* }; _r=${_r#* }; _s=${_r%% *}
        # outside the script's session: a detached app if that is us, else we were orphaned by a script that has ended
        [ "$_s" = "$MUS_SID" ] || { [ "$_p" != $$ ]; return; }
        case $_c in
            find|xargs|parallel|fd|fdfind|timeout|flock|watch|awk|gawk|mawk) ;;
            *) [ "$_p" = $$ ] || [ "/proc/$_p/exe" -ef /bin/bash ] || [ "/proc/$_p/exe" -ef /bin/sh ] || return 1 ;;
        esac
        [ "$_p" = "$MUS_SID" ] && return 0  # checked last: bash turns into its last command, which may be such a program
        _p=$_pp
    done
}

_mus_strip() {  # take the wrappers off PATH
    _q=":$PATH:"
    while case $_q in *":$MUS_SHIMS:"*) ;; *) false ;; esac; do _q="${_q%%":$MUS_SHIMS:"*}:${_q#*":$MUS_SHIMS:"}"; done
    _q=${_q#:}; PATH=${_q%:}
}

_mus_leave() {
    _mus_strip
    unset BASH_ENV MUS_SID MUS_RUN MUS_JOURNAL MUS_PYTHON MUS_SHIMS SUDO_ASKPASS
}
