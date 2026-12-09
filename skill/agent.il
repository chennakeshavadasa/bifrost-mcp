;;; agent.il -- SKILL side of bifrost-mcp
;;;
;;; Loaded into the CIW once per session.  Every action the agent takes
;;; afterwards is a short typed call into one of these procedures, and every
;;; answer comes back by being written to a plain text file that a terminal
;;; window displays, to be read back as pixels.
;;;
;;; Design rules, because this runs against someone's real design data:
;;;
;;;   * Nothing here deletes anything.  There is no call to ddDeleteObj,
;;;     dbDeleteObject or deleteCellView anywhere in this file, on purpose.
;;;   * Writes are refused unless the library is in ag_writeLibs.
;;;   * Cellviews opened for reading are deliberately NOT closed: the designer
;;;     may have the same cellview open in a window and dbClose would pull it
;;;     out from under them.  See ag_closeReads.
;;;   * The mirror's change stamp (ag_viewStamp) reads only the sizes and
;;;     times of the files in a view's directory.  It never opens, locks or
;;;     writes a design file, and it is relied on only where it is proven.
;;;   * Every entry point is wrapped in errset, so a mistake reports itself
;;;     instead of dropping the CIW into a debugger prompt the agent cannot
;;;     see and cannot escape.
;;;   * Only long-standing built-ins are used, so this loads on IC6.1.8 as
;;;     well as IC23.1.
;;;   * ASCII only: this file is typed onto the machine one keystroke at a
;;;     time over RFB, where there is no reliable way to send anything else.
;;;
;;; Load with:  load(simplifyFilename("~/.bifrost/agent.il"))

;; ------------------------------------------------------------------ globals

unless( boundp('ag_home)       ag_home = simplifyFilename("~/.bifrost"))
unless( boundp('ag_pageLines)  ag_pageLines = 40)
unless( boundp('ag_pageCols)   ag_pageCols = 108)
unless( boundp('ag_writeLibs)  ag_writeLibs = list("agent_scratch"))
unless( boundp('ag_closeReads) ag_closeReads = nil)
unless( boundp('ag_dryRun)     ag_dryRun = nil)
;; The schematic mirror's copies, per Bifrost session and cellview or
;; instance (ag_mirrorCheck): list(version lines stamp).
unless( boundp('ag_mirror)     ag_mirror = makeTable("ag_mirror" nil))
;; The change stamp: per cellview, the stamp at which what is open in this
;; Virtuoso is known to be what is on disk (ag_mirrorCheck, ag_markSaved).
unless( boundp('ag_diskStamp)  ag_diskStamp = makeTable("ag_diskStamp" nil))
;; Seconds the newest file of a view must be old before its stamp is used.
unless( boundp('ag_stampSettle) ag_stampSettle = 5)
;; One-trip transactions (ag_txCommit): plan parts held by plan id, newest
;; first, until the commit that brings the rest.
unless( boundp('ag_txPlans)    ag_txPlans = makeTable("ag_txPlans" nil))
;; How a value read back is read as a number (ag_siNumber), as the laptop
;; reads it: digits, then a scale, then a unit that carries no scale.
ag_digits = parseString("0 1 2 3 4 5 6 7 8 9")
ag_siScale = makeTable("ag_siScale" nil)
foreach( pair list(list("f" 1.0e-15) list("p" 1.0e-12) list("n" 1.0e-9)
                   list("u" 1.0e-6) list("m" 1.0e-3) list("k" 1.0e3) list("K" 1.0e3)
                   list("meg" 1.0e6) list("MEG" 1.0e6) list("Meg" 1.0e6)
                   list("g" 1.0e9) list("G" 1.0e9) list("t" 1.0e12) list("T" 1.0e12))
  ag_siScale[car(pair)] = cadr(pair))
ag_siUnits = list("Ohm" "ohm" "Hz" "F" "H" "V" "A" "W" "s" "m")
;; t once a cellview ag_open opened was found by ag_cvOpenNow; a string
;; (why) if one was not, which keeps the stamp off until agent.il loads again.
ag_openProof = nil

ag_version = "1.6.0"
ag_lines   = nil            ; every line of the last result
ag_curTok  = "load"         ; token of the call in flight
ag_emitted = nil            ; has a helper already produced output?
ag_quiet   = nil            ; inside ag_rqMany: answers are kept, not written

ag_outFile = sprintf(nil "/tmp/ag_out_%s.txt"
                     or(getShellEnvVar("USER") "agent"))
ag_logFile = strcat(ag_home "/actions.log")

;; Printable ASCII from code 32 up.  Used to get a character's code without
;; charToInt, which is not present in every Virtuoso release.
ag_ascii = strcat(" !\"#$%&'()*+,-./0123456789:;<=>?@"
                  "ABCDEFGHIJKLMNOPQRSTUVWXYZ[\\]^_`"
                  "abcdefghijklmnopqrstuvwxyz{|}~")

;; ---------------------------------------------------------------- utilities

procedure( ag_code(ch)
  ;; Code point of a one-character string, or 0 if it is not printable ASCII.
  let( (rest)
    rest = index(ag_ascii ch)
    if( rest then
        31 + (strlen(ag_ascii) - strlen(rest) + 1)
      else
        0)))

procedure( ag_adler(s)
  ;; Adler-32 of S, returned as list(a b) to stay inside 32-bit integers.
  ;;
  ;; The laptop computes the same pair with zlib and sends it with every
  ;; expression; a mismatch is what catches a keystroke that went missing in
  ;; transit.  Only addition and comparison are used -- no modulo, no bit
  ;; operations -- so the result is identical on every SKILL version.
  let( ((a 1) (b 0) n i c)
    n = strlen(s)
    i = 1
    while( i <= n
      c = ag_code(substring(s i 1))
      a = a + c
      when( a >= 65521 a = a - 65521)
      b = b + a
      when( b >= 65521 b = b - 65521)
      i = i + 1)
    list(a b)))

procedure( ag_split(s sep)
  ;; Split S on the one-character SEP, keeping empty fields.
  ;;
  ;; parseString would be shorter but it collapses runs of separators, which
  ;; silently drops the blank lines that make a netlist dump readable.
  let( (out (cur "") n i ch)
    n = strlen(s)
    i = 1
    while( i <= n
      ch = substring(s i 1)
      if( ch == sep then
          out = cons(cur out)
          cur = ""
        else
          cur = strcat(cur ch))
      i = i + 1)
    reverse(cons(cur out))))

procedure( ag_wrap(s @optional (width ag_pageCols))
  ;; Turn an arbitrary string into a list of lines no wider than WIDTH.
  let( (out rest)
    if( or(null(s) s == "") then
        list("")
      else
        progn(
          foreach( piece ag_split(s "\n")
            if( piece == "" then
                out = cons("" out)
              else
                progn(
                  rest = piece
                  while( strlen(rest) > width
                    out = cons(substring(rest 1 width) out)
                    rest = substring(rest width + 1))
                  out = cons(rest out))))
          reverse(out)))))

procedure( ag_str(x)
  ;; Best-effort printable form of any SKILL value.
  let( (r)
    r = errset(sprintf(nil "%L" x) nil)
    if( r then car(r) else "<unprintable>")))

procedure( ag_safe(form)
  ;; Evaluate FORM, returning its value or nil instead of raising.
  let( (r)
    r = errset(eval(form) nil)
    if( r then car(r) else nil)))

procedure( ag_strip(s)
  ;; Drop the surrounding quotes that %L puts around a string.
  let( (n)
    n = strlen(s)
    if( and(n > 1 substring(s 1 1) == "\"" substring(s n 1) == "\"") then
        substring(s 2 n - 2)
      else
        s)))

procedure( ag_trimNewline(s)
  let( (n)
    n = strlen(s)
    if( and(n > 0 substring(s n 1) == "\n") then substring(s 1 n - 1) else s)))

;; ------------------------------------------------------------------- output

procedure( ag_pageCount()
  let( (n)
    n = length(ag_lines)
    if( n < 1 then 1 else (n + ag_pageLines - 1) / ag_pageLines)))

procedure( ag_slice(lst from count)
  ;; COUNT elements of LST starting at zero-based FROM.
  let( (out (i 0) (taken 0))
    foreach( item lst
      when( and(i >= from taken < count)
        out = cons(item out)
        taken = taken + 1)
      i = i + 1)
    reverse(out)))

procedure( ag_writePage(n status)
  ;; Write page N of the current result to the output file.
  ;;
  ;; The header is machine readable so the reader can tell a complete page from a
  ;; half-painted one, and tell whose answer it is looking at.
  let( (total port body)
    total = ag_pageCount()
    when( n < 1 n = 1)
    when( n > total n = total)
    body = ag_slice(ag_lines (n - 1) * ag_pageLines ag_pageLines)
    port = and(!ag_quiet ag_safe('outfile(ag_outFile "w")))
    cond(
      (ag_quiet
        ;; Inside ag_rqMany: the batch writes every call's answer at its end.
        ;; A page written now would carry the batch's token, and a reader
        ;; waiting for it would take one call's answer for the batch's.
        ag_emitted = t
        t)
      (null(port)
        nil)
      (t
        progn(
          fprintf(port "<<AG v=%s tok=%s st=%s page=%d/%d lines=%d of=%d>>\n"
                  ag_version ag_curTok status n total length(body) length(ag_lines))
          foreach( line body fprintf(port "%s\n" line))
          fprintf(port "<<END tok=%s page=%d/%d>>\n" ag_curTok n total)
          close(port)
          ;; Anything that successfully wrote a page counts as having answered.
          ;; Without this, ag_page() would publish the page the caller asked
          ;; for and then ag_rq would immediately overwrite the file with the
          ;; return value of ag_page itself.
          ag_emitted = t
          t)))))

procedure( ag_emit(lines @optional (status "OK"))
  ;; Publish LINES as the result of the call in flight.
  ag_lines = if( listp(lines) then lines else list(ag_str(lines)))
  ag_status = status
  ag_writePage(1 status)
  t)

procedure( ag_page(n)
  ;; Re-publish page N of the last result.
  ag_writePage(n "OK")
  t)

procedure( ag_note(txt)
  ag_emit(ag_wrap(txt) "OK"))

;; ------------------------------------------------------------------ journal

procedure( ag_log(kind txt)
  ;; Append one line to the replayable action journal.
  let( (port)
    port = ag_safe('outfile(ag_logFile "a"))
    when( port
      fprintf(port "%s\t%s\t%s\t%s\n" getCurrentTime() ag_curTok kind txt)
      close(port)))
  t)

;; ------------------------------------------------------------- the protocol

procedure( ag_errText()
  let( (r)
    r = errset(errset.errset nil)
    if( and(r car(r)) then ag_str(car(r)) else "unknown SKILL error")))

procedure( ag_rq(tok ck1 ck2 expr)
  ;; Evaluate EXPR, but only if its checksum matches.
  ;;
  ;; This is the entry point for everything the agent does.  EXPR arrived as
  ;; keystrokes over a VNC link, where a dropped character is a real possibility,
  ;; and CK1/CK2 are the Adler-32 halves computed on the laptop before sending.  A
  ;; mismatch is reported rather than evaluated, because an expression that lost a
  ;; character can still be perfectly valid SKILL -- and mean something else
  ;; entirely.  Silently sizing the wrong transistor is the failure this prevents.
  ag_curTok = tok
  ag_emitted = nil
  ag_quiet = nil
  let( (sum res)
    sum = ag_adler(expr)
    if( !(and(car(sum) == ck1 cadr(sum) == ck2)) then
        ag_emit(list(
            sprintf(nil "checksum mismatch: computed %d %d, sender said %d %d"
                    car(sum) cadr(sum) ck1 ck2)
            "the expression was corrupted in transit; it was NOT evaluated"
            sprintf(nil "received %d chars: %s" strlen(expr) expr))
          "ERRCK")
      else
        progn(
          ag_log("eval" expr)
          res = errset(evalstring(expr) t)
          cond(
            (null(res)
             ag_emit(cons("SKILL error:" ag_wrap(ag_errText())) "ERR"))
            (ag_emitted t)
            (t ag_emit(ag_wrap(ag_str(car(res)))  "OK")))))
    t))

procedure( ag_join(strs sep)
  ;; STRS, a list of strings, joined by SEP.
  let( (out)
    foreach( s strs
      out = if( out then strcat(out sep s) else s))
    if( out then out else "")))

procedure( ag_rqMany(tok ck1 ck2 exprs)
  ;; Evaluate each of EXPRS in order, as ag_rq evaluates one, and publish
  ;; their answers as one result: each call's answer after a line
  ;; "<<CALL i/n st=STATUS lines=k>>", its K lines after it.  This is how a
  ;; batch goes over VNC: one typed call and one read for many expressions.
  ;;
  ;; CK1/CK2 are the Adler-32 halves of the expressions joined by newlines
  ;; (none holds one), so a character lost anywhere, in an expression or
  ;; between two, refuses the whole batch and none of it runs.  Each call is
  ;; journalled and evaluated under its own token, TOK.i.  While they run,
  ;; nothing is written to the output file (ag_quiet): a reader waiting for
  ;; TOK must not take one call's answer for the batch's.
  ag_curTok = tok
  ag_emitted = nil
  ag_quiet = nil
  let( (joined sum out (i 0) n res)
    when( and(listp(exprs) null(setof(e exprs !stringp(e))))
      joined = ag_join(exprs "\n")
      sum = ag_adler(joined))
    if( !(and(sum car(sum) == ck1 cadr(sum) == ck2)) then
        ag_emit(list(
            if( sum then
                sprintf(nil "checksum mismatch: computed %d %d, sender said %d %d"
                        car(sum) cadr(sum) ck1 ck2)
              else
                "the batch did not arrive as a list of strings")
            "the batch was corrupted in transit; NONE of it was evaluated")
          "ERRCK")
      else
        progn(
          n = length(exprs)
          ag_quiet = t
          foreach( expr exprs
            i = i + 1
            ag_curTok = sprintf(nil "%s.%d" tok i)
            ag_emitted = nil
            ag_log("eval" expr)
            res = errset(evalstring(expr) t)
            cond(
              (null(res)
               ag_lines = cons("SKILL error:" ag_wrap(ag_errText()))
               ag_status = "ERR")
              (ag_emitted t)
              (t ag_lines = ag_wrap(ag_str(car(res)))
                 ag_status = "OK"))
            out = cons(sprintf(nil "<<CALL %d/%d st=%s lines=%d>>"
                               i n ag_status length(ag_lines)) out)
            foreach( line ag_lines out = cons(line out)))
          ag_quiet = nil
          ag_curTok = tok
          ag_emit(reverse(out) "OK")))
    t))

procedure( ag_ping(@optional (what "pong"))
  ag_emit(list(
    sprintf(nil "%s version=%s out=%s" what ag_version ag_outFile)
    sprintf(nil "writeLibs=%s dryRun=%s" ag_str(ag_writeLibs) ag_str(ag_dryRun))
    sprintf(nil "page=%dx%d" ag_pageLines ag_pageCols))))

;; ------------------------------------------------------------------ reading

procedure( ag_listLibs(@optional (pattern nil))
  ;; Every library in the current cds.lib, one per line.
  let( (names)
    foreach( lib ddGetLibList()
      when( and(lib~>name or(null(pattern) rexMatchp(pattern lib~>name)))
        names = cons(lib~>name names)))
    names = sort(reverse(names) 'alphalessp)
    ag_emit(cons(sprintf(nil "LIBS %d" length(names)) names))))

procedure( ag_listCells(lib @optional (pattern nil))
  let( (obj names)
    obj = ddGetObj(lib)
    if( null(obj) then
        ag_emit(list(sprintf(nil "no such library: %s" lib)) "ERR")
      else
        progn(
          foreach( cell obj~>cells
            when( and(cell~>name or(null(pattern) rexMatchp(pattern cell~>name)))
              names = cons(cell~>name names)))
          names = sort(reverse(names) 'alphalessp)
          ag_emit(cons(sprintf(nil "CELLS %s %d" lib length(names)) names))))))

procedure( ag_listViews(lib cell)
  let( (obj names)
    obj = ddGetObj(lib cell)
    if( null(obj) then
        ag_emit(list(sprintf(nil "no such cell: %s/%s" lib cell)) "ERR")
      else
        progn(
          foreach( view obj~>views
            when( view~>name names = cons(view~>name names)))
          names = sort(reverse(names) 'alphalessp)
          ag_emit(cons(sprintf(nil "VIEWS %s/%s %d" lib cell length(names)) names))))))

procedure( ag_open(lib cell @optional (view "schematic") (mode "r"))
  ;; Open a cellview, returning nil on failure instead of raising.  The first
  ;; cellview it opens also tests ag_cvOpenNow, which the change stamp relies
  ;; on: it must find that very cellview open (ag_openProof).
  let( (r)
    r = errset(dbOpenCellViewByType(lib cell view nil mode) nil)
    when( and(r car(r) null(ag_openProof))
      ag_openProof = if( eq(ag_cvOpenNow(lib cell view) car(r)) then t
                       else "ag_cvOpenNow did not find a cellview just opened"))
    if( r then car(r) else nil)))

;; ------------------------------------------------------- the change stamp
;;
;; A mirror check (ag_mirrorCheck) normally reads the cell again and compares
;; it with the copy.  The stamp lets it skip that read when nothing can have
;; changed: the files of the view's directory have the same sizes and times
;; as when the copy was last compared, the cellview has no unsaved changes,
;; and what is open in this Virtuoso is known to be what is on disk.  Where
;; any of that cannot be shown, the stamp is nil and the cell is read.

procedure( ag_cvOpenNow(lib cell view)
  ;; The cellview LIB/CELL/VIEW if it is open in this Virtuoso, nil if it is
  ;; not, or 'unknown when that cannot be told.  Opens and closes nothing.
  let( (r)
    r = errset(
          cond(
            (fboundp('dbFindOpenCellViewByName)
             list(dbFindOpenCellViewByName(lib cell view)))
            (fboundp('dbFindOpenCellView)
             list(dbFindOpenCellView(ddGetObj(lib) cell view)))
            (fboundp('dbGetOpenCellViews)
             list(car(setof(cv dbGetOpenCellViews()
                            and(cv~>cellName == cell cv~>viewName == view
                                cv~>libName == lib)))))
            (t nil))
          nil)
    if( and(r car(r)) then car(car(r)) else 'unknown)))

procedure( ag_viewFiles(lib cell view)
  ;; The files of LIB/CELL/VIEW's directory: list(stamp newest count), where
  ;; STAMP is "name:size:time;" for each file (edit locks left out) and
  ;; NEWEST the latest modification time.  nil when the directory cannot be
  ;; read or a file goes while it is read.  Reads sizes and times only.
  let( (r)
    r = errset(
          when( and(fboundp('ddGetObjReadPath) fboundp('getDirFiles)
                    fboundp('fileTimeModified) fboundp('fileLength))
            let( (dir path tm (stamp "") (newest 0) (count 0) (whole t))
              dir = ddGetObjReadPath(ddGetObj(lib cell view))
              when( dir
                foreach( name sort(getDirFiles(dir) 'alphalessp)
                  unless( or(name == "." name == ".."
                             member("cdslck" parseString(name ".")))
                    path = strcat(dir "/" name)
                    tm = fileTimeModified(path)
                    if( integerp(tm) then
                        progn(
                          stamp = strcat(stamp sprintf(nil "%s:%d:%d;" name
                                                       fileLength(path) tm))
                          newest = max(newest tm)
                          count = count + 1)
                      else
                        whole = nil)))
                when( and(whole count > 0) list(stamp newest count)))))
          nil)
    and(r car(r))))

procedure( ag_viewStamp(lib cell view open)
  ;; The change stamp of LIB/CELL/VIEW, or nil when it cannot be relied on.
  ;; OPEN is what ag_cvOpenNow said.  nil when: no cellview opened since
  ;; agent.il loaded has shown that ag_cvOpenNow finds open cellviews;
  ;; whether the cellview is open cannot be told; it is open with changes not
  ;; saved, which its files do not show; its directory cannot be read; or its
  ;; newest file is less than ag_stampSettle seconds old by this machine's
  ;; clock, or newer than it.  File times count whole seconds, so a save in
  ;; the same second could leave a fresh stamp unchanged; a settled one
  ;; differs from the stamp of any later save.
  let( (mod files now)
    mod = cond(
            (null(open) list(nil))
            (eq(open 'unknown) nil)
            (t errset(open~>modifiedButNotSaved nil)))
    when( and(eq(ag_openProof t) mod null(car(mod)) fboundp('stringToTime))
      files = ag_viewFiles(lib cell view)
      now = car(errset(stringToTime(getCurrentTime()) nil))
      when( and(files integerp(now) cadr(files) <= now - ag_stampSettle)
        car(files)))))

procedure( ag_markSaved(lib cell view cv)
  ;; Bifrost has just saved CV, so what is open is what is on disk, at the
  ;; stamp its files have now.  ag_mirrorCheck uses that once the files are
  ;; ag_stampSettle seconds old.  A cellview still marked modified is not
  ;; recorded, and an older record is dropped.
  let( (mod files slot)
    slot = sprintf(nil "%s/%s/%s" lib cell view)
    mod = errset(cv~>modifiedButNotSaved nil)
    files = and(mod null(car(mod)) ag_viewFiles(lib cell view))
    ag_diskStamp[slot] = and(files car(files))
    t))

;; Parameters worth printing for an analog device.  Anything outside this list
;; is noise in a schematic dump; ag_getInst prints everything when needed.
ag_paramWhitelist = list("w" "l" "nf" "fingers" "m" "multi" "wf" "nfin"
                         "fw" "fpitch" "r" "c" "val" "value" "vdc" "vac"
                         "idc" "model" "segs" "mult" "area" "pj" "trise")

procedure( ag_instParams(inst)
  ;; Whitelisted CDF parameters of INST as a 'k=v ' string.
  let( ((out "") cdf p v)
    cdf = ag_safe('cdfGetInstCDF(inst))
    when( cdf
      foreach( name ag_paramWhitelist
        p = ag_safe('cdfFindParamByName(cdf name))
        v = if( p then ag_safe('getq(p 'value)) else nil)
        when( and(v ag_str(v) != "\"\"" ag_str(v) != "nil")
          out = strcat(out sprintf(nil "%s=%s " name ag_strip(ag_str(v)))))))
    out))

procedure( ag_instConns(inst)
  ;; Terminal-to-net map of INST as 'T=net ' pairs.
  let( ((out "") its tn nn)
    its = ag_safe('getq(inst 'instTerms))
    when( its
      foreach( it its
        tn = ag_safe('getq(it 'name))
        nn = ag_safe('getq(ag_safe('getq(it 'net)) 'name))
        when( tn
          out = strcat(out sprintf(nil "%s=%s " tn or(nn "<open>"))))))
    out))

procedure( ag_schLines(lib cell view)
  ;; The lines ag_getSch prints for LIB/CELL/VIEW: one per instance, plus pins
  ;; and nets.  nil if the cellview cannot be opened.  ag_getSch and
  ;; ag_schSync both read through here, so they see exactly the same text.
  ;;
  ;; Instances whose master lives in the 'basic' library -- wires, pins, ipins --
  ;; are skipped: they are never what the question is about and they would swamp
  ;; the page budget.
  let( (cv lines (count 0) (skipped 0) mlib mcell nm (pins "") (nets "") (nn 0))
    cv = ag_open(lib cell view)
    when( cv
      lines = list(sprintf(nil "SCH %s/%s/%s" lib cell view))
      foreach( inst cv~>instances
        mlib  = ag_safe('getq(ag_safe('getq(inst 'master)) 'libName))
        mcell = ag_safe('getq(ag_safe('getq(inst 'master)) 'cellName))
        nm    = ag_safe('getq(inst 'name))
        if( mlib == "basic" then
            skipped = skipped + 1
          else
            progn(
              count = count + 1
              lines = cons(sprintf(nil "I %s %s/%s %s| %s"
                                   or(nm "?") or(mlib "?") or(mcell "?")
                                   ag_instParams(inst) ag_instConns(inst))
                           lines))))
      foreach( term cv~>terminals
        when( term~>name
          pins = strcat(pins sprintf(nil "%s:%s " term~>name
                                     or(ag_safe('getq(term 'direction)) "?")))))
      lines = cons(strcat("PINS " pins) lines)
      foreach( net cv~>nets
        when( net~>name
          nn = nn + 1
          nets = strcat(nets net~>name " ")))
      lines = cons(sprintf(nil "NETS %d %s" nn nets) lines)
      lines = cons(sprintf(nil "COUNT instances=%d skipped_basic=%d" count skipped) lines)
      when( ag_closeReads errset(dbClose(cv) nil))
      reverse(lines))))

procedure( ag_getSch(lib cell @optional (view "schematic"))
  ;; One line per instance, plus pins and nets.  The workhorse read.
  let( (lines)
    lines = ag_schLines(lib cell view)
    if( null(lines) then
        ag_emit(list(sprintf(nil "cannot open %s/%s/%s for reading" lib cell view)) "ERR")
      else
        ag_emit(lines))))

procedure( ag_instLines(lib cell inst view)
  ;; What ag_getInst prints for INST in LIB/CELL/VIEW: list(lines nil), or
  ;; list(nil why) when the cellview cannot be opened or has no such
  ;; instance.  ag_getInst and ag_instSync both read through here, so they
  ;; see exactly the same text.
  let( (cv target lines cdf pn pv)
    cv = ag_open(lib cell view)
    if( null(cv) then
        list(nil sprintf(nil "cannot open %s/%s/%s" lib cell view))
      else
        progn(
          foreach( i cv~>instances when( i~>name == inst target = i))
          if( null(target) then
              list(nil sprintf(nil "no instance named %s in %s/%s" inst lib cell))
            else
              progn(
                lines = list(
                  sprintf(nil "INST %s in %s/%s/%s" inst lib cell view)
                  sprintf(nil "MASTER %s/%s"
                          ag_str(ag_safe('getq(ag_safe('getq(target 'master)) 'libName)))
                          ag_str(ag_safe('getq(ag_safe('getq(target 'master)) 'cellName)))))
                cdf = ag_safe('cdfGetInstCDF(target))
                if( null(cdf) then
                    lines = cons("no CDF for this instance" lines)
                  else
                    foreach( p cdf~>parameters
                      pn = ag_safe('getq(p 'name))
                      pv = ag_safe('getq(p 'value))
                      when( pn
                        lines = cons(sprintf(nil "P %s = %s" pn ag_strip(ag_str(pv))) lines))))
                lines = cons(strcat("CONN " ag_instConns(target)) lines)
                list(reverse(lines) nil)))))))

procedure( ag_mirrorCheck(slot lib cell view ver mode inst)
  ;; One mirror check, for ag_schSync (INST nil: the whole cell, as ag_getSch
  ;; prints it) and ag_instSync (INST: one instance, as ag_getInst prints it).
  ;;
  ;; SLOT names the Bifrost session and what it holds; ag_mirror keeps, per
  ;; slot, the version and lines last sent and the change stamp at which they
  ;; were compared, when there is one.  VER is the version the laptop holds
  ;; (0 for none).  The answer is one line, "MIRROR same VER how", when the
  ;; text is what the laptop holds, else "MIRROR changed N how" and every
  ;; line, kept here as version N.  HOW says how that was decided: "stamp"
  ;; when the change stamp showed nothing could have changed, so the cell
  ;; was not read; "read" when it was read and the text compared.  MODE
  ;; "read" always reads.
  ;;
  ;; The stamp answers only when all hold: the copy was compared at this same
  ;; stamp; the stamp is not nil (ag_viewStamp: no unsaved changes, files
  ;; settled); and either the cellview is not open, so a read would load
  ;; what is on disk, or what is open is known to be what is on disk at that
  ;; stamp (ag_diskStamp).  That is known when a read loaded it from disk, or
  ;; Bifrost saved it (ag_markSaved), at that stamp: since then nothing has
  ;; been saved (the stamp would differ) and nothing is unsaved.
  let( (cvName held open s0 got lines why s1 known stamp nv)
    cvName = sprintf(nil "%s/%s/%s" lib cell view)
    held = ag_mirror[slot]
    open = ag_cvOpenNow(lib cell view)
    s0 = ag_viewStamp(lib cell view open)
    if( and(mode != "read" held car(held) == ver s0 caddr(held) == s0
            or(null(open) ag_diskStamp[cvName] == s0)) then
        ag_emit(list(sprintf(nil "MIRROR same %d %s" ver "stamp")))
      else
        progn(
          if( inst then
              progn(
                got = ag_instLines(lib cell inst view)
                lines = car(got)
                why = cadr(got))
            else
              progn(
                lines = ag_schLines(lib cell view)
                why = sprintf(nil "cannot open %s/%s/%s for reading" lib cell view)))
          if( null(lines) then
              ag_emit(list(why) "ERR")
            else
              progn(
                ;; What was read is what is on disk at stamp S1 when the files
                ;; did not change while it was read, and the read loaded the
                ;; cellview from disk or it was already known to match it.
                s1 = ag_viewStamp(lib cell view ag_cvOpenNow(lib cell view))
                known = and(s1 s1 == s0 or(null(open) ag_diskStamp[cvName] == s1))
                cond(
                  (known ag_diskStamp[cvName] = s1)
                  (and(s1 ag_diskStamp[cvName] ag_diskStamp[cvName] != s1)
                   ag_diskStamp[cvName] = nil))
                stamp = and(known s1)
                if( and(held car(held) == ver equal(cadr(held) lines)) then
                    progn(
                      ag_mirror[slot] = list(ver cadr(held) stamp)
                      ag_emit(list(sprintf(nil "MIRROR same %d %s" ver "read"))))
                  else
                    progn(
                      nv = if( held then car(held) + 1 else 1)
                      ag_mirror[slot] = list(nv lines stamp)
                      ag_emit(cons(sprintf(nil "MIRROR changed %d %s" nv "read")
                                   lines))))))))))

procedure( ag_schSync(key lib cell view ver @optional (mode "stamp"))
  ;; The schematic mirror's check: is LIB/CELL/VIEW still what the laptop holds?
  ;;
  ;; KEY names one Bifrost session and VER the version of the copy it holds (0
  ;; for none).  The answer is "MIRROR same VER how" when nothing changed, else
  ;; "MIRROR changed N how" and every line as ag_getSch prints them; see
  ;; ag_mirrorCheck.  The text itself is compared, not a checksum of it, so no
  ;; change goes unseen; the change stamp skips the read only where it shows
  ;; the text cannot differ.
  ag_mirrorCheck(sprintf(nil "%s %s/%s/%s" key lib cell view)
                 lib cell view ver mode nil))

procedure( ag_instSync(key lib cell inst view ver @optional (mode "stamp"))
  ;; The same check for one instance, as ag_getInst prints it: every CDF
  ;; parameter, its master and its connections.
  ag_mirrorCheck(sprintf(nil "%s %s/%s/%s %s" key lib cell view inst)
                 lib cell view ver mode inst))

procedure( ag_getInst(lib cell inst @optional (view "schematic"))
  ;; Every CDF parameter of one instance, not just the whitelist.
  let( (got)
    got = ag_instLines(lib cell inst view)
    if( car(got) then
        ag_emit(car(got))
      else
        ag_emit(list(cadr(got)) "ERR"))))

procedure( ag_stampInfo(lib cell @optional (view "schematic"))
  ;; What the change stamp sees for LIB/CELL/VIEW, for skill_selftest and for
  ;; checking the stamp by hand on a Virtuoso it has not met.  Reads file
  ;; sizes and times only; opens nothing.
  let( (open mod files now stamp)
    open = ag_cvOpenNow(lib cell view)
    mod = cond(
            (null(open) list(nil))
            (eq(open 'unknown) nil)
            (t errset(open~>modifiedButNotSaved nil)))
    files = ag_viewFiles(lib cell view)
    now = and(fboundp('stringToTime) car(errset(stringToTime(getCurrentTime()) nil)))
    stamp = ag_viewStamp(lib cell view open)
    ag_emit(list(
      sprintf(nil "STAMP %s/%s/%s" lib cell view)
      sprintf(nil "proof %s" cond((eq(ag_openProof t) "t")
                                  (stringp(ag_openProof) ag_openProof)
                                  (t "not yet")))
      sprintf(nil "open %s" cond((eq(open 'unknown) "unknown") (open "t") (t "nil")))
      sprintf(nil "modified %s" cond((null(mod) "unknown") (car(mod) "t") (t "nil")))
      sprintf(nil "files %s" if( files then sprintf(nil "%d" caddr(files)) else "unreadable"))
      sprintf(nil "age %s" if( and(files integerp(now))
                                 sprintf(nil "%d" now - cadr(files))
                               "unknown"))
      sprintf(nil "settle %d" ag_stampSettle)
      sprintf(nil "stamp %s" if( stamp then "t" else "nil"))
      sprintf(nil "on_disk %s" if( and(stamp ag_diskStamp[sprintf(nil "%s/%s/%s"
                                                                    lib cell view)] == stamp)
                                   "t" "nil"))))))

procedure( ag_cat(path @optional (maxLines 2000))
  ;; Dump a text file -- a simulation log, an OCEAN result, a PSF ascii file.
  let( (port lines (n 0) line)
    port = ag_safe('infile(simplifyFilename(path)))
    if( null(port) then
        ag_emit(list(sprintf(nil "cannot read %s" path)) "ERR")
      else
        progn(
          while( and(gets(line port) n < maxLines)
            n = n + 1
            lines = cons(ag_trimNewline(line) lines))
          close(port)
          ag_emit(cons(sprintf(nil "FILE %s lines=%d" path n) reverse(lines)))))))

procedure( ag_getHier(lib cell @optional (view "schematic") (maxDepth 6)
                      (maxNodes 400))
  ;; Walk a design hierarchy and emit it as an indented tree.
  ;;
  ;; Depth and node count are both capped, because a full custom hierarchy can
  ;; be tens of thousands of instances and the only channel out of here is a
  ;; screenshot. Hitting a cap is reported rather than silently truncating.
  let( (lines (count 0) (truncated nil) seen)
    seen = makeTable("ag_seen" nil)
    lines = list(sprintf(nil "HIER %s/%s/%s maxDepth=%d" lib cell view maxDepth))

    ;; Note: SKILL's let-bound variables are dynamically scoped, so this
    ;; helper sees count, truncated, seen and lines from its caller. There is
    ;; deliberately no return() here -- return only works inside prog, not
    ;; inside procedure or let, so the recursion guard is written as an if.
    procedure( ag_hierWalk(l c v depth prefix)
      let( (cv key mlib mcell nm)
        if( or(count >= maxNodes depth > maxDepth) then
            truncated = t
          else
            progn(
              key = sprintf(nil "%s/%s/%s" l c v)
              if( seen[key] then
                  lines = cons(sprintf(nil "%s(%s already shown)" prefix key)
                               lines)
                else
                  progn(
                    seen[key] = t
                    cv = ag_open(l c v)
                    if( null(cv) then
                        lines = cons(sprintf(nil "%s<cannot open %s>" prefix key)
                                     lines)
                      else
                        foreach( inst cv~>instances
                          mlib  = ag_safe('getq(ag_safe('getq(inst 'master)) 'libName))
                          mcell = ag_safe('getq(ag_safe('getq(inst 'master)) 'cellName))
                          nm    = ag_safe('getq(inst 'name))
                          unless( or(null(mlib) mlib == "basic"
                                     mlib == "analogLib")
                            count = count + 1
                            lines = cons(sprintf(nil "%sI %s %s/%s" prefix
                                                 or(nm "?") mlib mcell) lines)
                            ag_hierWalk(mlib mcell v depth + 1
                                        strcat(prefix "  ")))))))))
        t))

    ag_hierWalk(lib cell view 0 "")
    lines = cons(sprintf(nil "NODES %d truncated=%s" count
                         if( truncated then "YES" else "no")) lines)
    ag_emit(reverse(lines))))

procedure( ag_getLayout(lib cell @optional (view "layout"))
  ;; Layout instances, the cell boundary, and a shape count per layer.
  ;;
  ;; Every shape individually would be far too much to read back over this
  ;; channel; counts per layer-purpose pair answer most of the questions that
  ;; actually get asked, and stream the GDS out when they do not.
  let( (cv lines (ninst 0) tally key bb)
    cv = ag_open(lib cell view)
    if( null(cv) then
        ag_emit(list(sprintf(nil "cannot open %s/%s/%s" lib cell view)) "ERR")
      else
        progn(
          tally = makeTable("ag_tally" 0)
          lines = list(sprintf(nil "LAYOUT %s/%s/%s" lib cell view))
          bb = ag_safe('getq(cv 'bBox))
          when( bb lines = cons(sprintf(nil "BBOX %s" ag_str(bb)) lines))
          foreach( inst cv~>instances
            ninst = ninst + 1
            lines = cons(sprintf(nil "I %s %s/%s at %s %s"
                                 ag_str(ag_safe('getq(inst 'name)))
                                 ag_str(ag_safe('getq(ag_safe('getq(inst 'master)) 'libName)))
                                 ag_str(ag_safe('getq(ag_safe('getq(inst 'master)) 'cellName)))
                                 ag_str(ag_safe('getq(inst 'xy)))
                                 ag_str(ag_safe('getq(inst 'orient)))) lines))
          foreach( shape ag_safe('getq(cv 'shapes))
            key = sprintf(nil "%s/%s"
                          ag_str(ag_safe('getq(shape 'layerName)))
                          ag_str(ag_safe('getq(shape 'purpose))))
            tally[key] = tally[key] + 1)
          foreach( k tally
            lines = cons(sprintf(nil "SHAPES %s %d" k tally[k]) lines))
          lines = cons(sprintf(nil "COUNT instances=%d" ninst) lines)
          ag_emit(reverse(lines))))))

procedure( ag_getSymbol(lib cell @optional (view "symbol"))
  ;; A symbol's pins and their directions: what a parent sees of this cell.
  let( (cv lines (n 0))
    cv = ag_open(lib cell view)
    if( null(cv) then
        ag_emit(list(sprintf(nil "cannot open %s/%s/%s" lib cell view)) "ERR")
      else
        progn(
          lines = list(sprintf(nil "SYMBOL %s/%s/%s" lib cell view))
          foreach( term cv~>terminals
            n = n + 1
            lines = cons(sprintf(nil "PIN %s %s"
                                 ag_str(ag_safe('getq(term 'name)))
                                 ag_str(ag_safe('getq(term 'direction)))) lines))
          lines = cons(sprintf(nil "COUNT pins=%d" n) lines)
          ag_emit(reverse(lines))))))

procedure( ag_getProps(lib cell @optional (view "schematic"))
  ;; Every property on a cellview, which is where site-specific metadata and
  ;; a good deal of PDK state tends to live.
  let( (cv lines)
    cv = ag_open(lib cell view)
    if( null(cv) then
        ag_emit(list(sprintf(nil "cannot open %s/%s/%s" lib cell view)) "ERR")
      else
        progn(
          lines = list(sprintf(nil "PROPS %s/%s/%s" lib cell view))
          foreach( prop ag_safe('getq(cv 'prop))
            lines = cons(sprintf(nil "P %s = %s"
                                 ag_str(ag_safe('getq(prop 'name)))
                                 ag_str(ag_safe('getq(prop 'value)))) lines))
          ag_emit(reverse(lines))))))

procedure( ag_version_info()
  ;; Which Virtuoso this is. Worth recording in the journal: several of the
  ;; calls here have had their signatures change between releases.
  ag_emit(list(
    sprintf(nil "VERSION %s" ag_str(ag_safe('getVersion())))
    sprintf(nil "AGENT %s" ag_version)
    sprintf(nil "USER %s" ag_str(getShellEnvVar("USER")))
    sprintf(nil "CWD %s" ag_str(ag_safe('getWorkingDir()))))))

;; ------------------------------------------------------------------ writing

procedure( ag_mayWrite(lib)
  let( (ok)
    foreach( allowed ag_writeLibs when( allowed == lib ok = t))
    ok))

procedure( ag_refuse(lib what)
  ag_emit(list(
      sprintf(nil "refusing to %s in library %s" what lib)
      sprintf(nil "ag_writeLibs is %s" ag_str(ag_writeLibs))
      "add a library to ag_writeLibs only if it is genuinely a scratch library")
    "ERRPOLICY"))

procedure( ag_setParam(lib cell inst param value @optional (view "schematic"))
  ;; Set one CDF parameter, run the CDF callback, check, then save.
  ;;
  ;; The callback matters: in most PDKs a device's visible parameters are derived
  ;; (fingers and total width, say), and assigning a value without letting the
  ;; callback run leaves the instance internally inconsistent -- it will look right
  ;; in the schematic and simulate as something else.
  if( !ag_mayWrite(lib) then
      ag_refuse(lib "set a parameter")
    else
      let( (cv target lines p cdf cb r chk sv)
        cv = ag_open(lib cell view "a")
        if( null(cv) then
            ag_emit(list(sprintf(nil "cannot open %s/%s/%s for edit" lib cell view)) "ERR")
          else
            progn(
              foreach( i cv~>instances when( i~>name == inst target = i))
              if( null(target) then
                  ag_emit(list(sprintf(nil "no instance %s in %s/%s" inst lib cell)) "ERR")
                else
                  progn(
                    cdf = ag_safe('cdfGetInstCDF(target))
                    p = if( cdf then ag_safe('cdfFindParamByName(cdf param)) else nil)
                    if( null(p) then
                        ag_emit(list(sprintf(nil "instance %s has no CDF parameter %s"
                                             inst param)) "ERR")
                      else
                        progn(
                          lines = list(
                            sprintf(nil "SETPARAM %s/%s %s.%s" lib cell inst param)
                            sprintf(nil "before %s" ag_strip(ag_str(p~>value))))
                          if( ag_dryRun then
                              progn(
                                lines = cons(sprintf(nil "DRYRUN would set to %s" value) lines)
                                ag_emit(reverse(lines) "DRYRUN"))
                            else
                              progn(
                                ag_log("setParam"
                                       sprintf(nil "%s/%s %s.%s -> %s"
                                               lib cell inst param value))
                                r = errset(p~>value = value nil)
                                when( null(r) lines = cons("assignment raised" lines))
                                cb = ag_safe('getq(p 'callback))
                                when( and(cb cb != "")
                                  cdfgData = cdf
                                  r = errset(evalstring(cb) nil)
                                  lines = cons(if( r then "callback ok"
                                                 else "callback raised") lines))
                                lines = cons(sprintf(nil "after %s"
                                                     ag_strip(ag_str(p~>value))) lines)
                                chk = errset(schCheck(cv) nil)
                                lines = cons(sprintf(nil "schCheck %s"
                                                     if( chk then ag_str(car(chk))
                                                       else "raised")) lines)
                                sv = errset(dbSave(cv) nil)
                                when( sv ag_markSaved(lib cell view cv))
                                lines = cons(if( sv then "saved" else "dbSave FAILED") lines)
                                ag_emit(reverse(lines)))))))))))))

procedure( ag_check(lib cell @optional (view "schematic"))
  ;; Run schCheck and report, without saving.
  let( (cv chk)
    cv = ag_open(lib cell view)
    if( null(cv) then
        ag_emit(list(sprintf(nil "cannot open %s/%s/%s" lib cell view)) "ERR")
      else
        progn(
          chk = errset(schCheck(cv) nil)
          ag_emit(list(
            sprintf(nil "CHECK %s/%s/%s" lib cell view)
            sprintf(nil "result %s" if( chk then ag_str(car(chk)) else "raised"))))))))

procedure( ag_checkAndSave(lib cell @optional (view "schematic"))
  if( !ag_mayWrite(lib) then
      ag_refuse(lib "save")
    else
      let( (cv chk sv)
        cv = ag_open(lib cell view "a")
        if( null(cv) then
            ag_emit(list(sprintf(nil "cannot open %s/%s/%s for edit" lib cell view)) "ERR")
          else
            progn(
              chk = errset(schCheck(cv) nil)
              if( ag_dryRun then
                  ag_emit(list("DRYRUN check only"
                               sprintf(nil "schCheck %s"
                                       if( chk then ag_str(car(chk)) else "raised")))
                    "DRYRUN")
                else
                  progn(
                    ag_log("save" sprintf(nil "%s/%s/%s" lib cell view))
                    sv = errset(dbSave(cv) nil)
                    when( sv ag_markSaved(lib cell view cv))
                    ag_emit(list(
                      sprintf(nil "CHECKSAVE %s/%s/%s" lib cell view)
                      sprintf(nil "schCheck %s" if( chk then ag_str(car(chk)) else "raised"))
                      if( sv then "saved" else "dbSave FAILED"))))))))))

procedure( ag_stampSelfTest(lib cell inst param value @optional (view "schematic"))
  ;; For skill_selftest only: does the change stamp see a change that is not
  ;; saved yet?  Sets one CDF parameter WITHOUT saving, reads the cellview's
  ;; modifiedButNotSaved flag and the stamp, then saves.  While the change is
  ;; unsaved the flag must be t and the stamp nil: the files do not show such
  ;; a change, only the flag does.  Writable (scratch) libraries only.
  if( !ag_mayWrite(lib) then
      ag_refuse(lib "run the change stamp's self-test")
    else
      let( (cv target cdf p setOk unsaved stampUnsaved sv saved)
        cv = ag_open(lib cell view "a")
        when( cv
          foreach( i cv~>instances when( i~>name == inst target = i))
          cdf = and(target ag_safe('cdfGetInstCDF(target)))
          p = and(cdf ag_safe('cdfFindParamByName(cdf param))))
        cond(
          (null(cv)
           ag_emit(list(sprintf(nil "cannot open %s/%s/%s for edit" lib cell view)) "ERR"))
          (null(p)
           ag_emit(list(sprintf(nil "no CDF parameter %s on %s in %s/%s"
                                param inst lib cell)) "ERR"))
          (ag_dryRun
           ag_emit(list("DRYRUN the stamp self-test writes; nothing was changed") "DRYRUN"))
          (t
           ag_log("stampSelfTest" sprintf(nil "%s/%s %s.%s -> %s" lib cell inst param value))
           setOk = errset(p~>value = value nil)
           unsaved = errset(cv~>modifiedButNotSaved nil)
           stampUnsaved = ag_viewStamp(lib cell view ag_cvOpenNow(lib cell view))
           sv = errset(dbSave(cv) nil)
           when( sv ag_markSaved(lib cell view cv))
           saved = errset(cv~>modifiedButNotSaved nil)
           ag_emit(list(
             sprintf(nil "STAMPTEST %s/%s/%s %s.%s" lib cell view inst param)
             sprintf(nil "set %s" if( setOk then "t" else "raised"))
             sprintf(nil "unsaved_modified %s"
                     cond((null(unsaved) "unknown") (car(unsaved) "t") (t "nil")))
             sprintf(nil "unsaved_stamp %s" if( stampUnsaved then "t" else "nil"))
             sprintf(nil "saved %s" if( sv then "t" else "FAILED"))
             sprintf(nil "saved_modified %s"
                     cond((null(saved) "unknown") (car(saved) "t") (t "nil"))))))))))

;; ------------------------------------------------- one-trip transactions
;;
;; A transaction's parameter changes go to Virtuoso as one plan and land in
;; one call: every one of them, or none.  A plan too long for one typed call
;; comes in parts (ag_txPlan); ag_txCommit brings the last part and the
;; number of changes, so a part that went missing writes nothing.

procedure( ag_siNumber(text)
  ;; TEXT as a number, read the way the laptop reads a value it compares
  ;; (verify.parse_si in bifrost-mcp): a sign, digits with a point and an
  ;; exponent, then at most a scale (ag_siScale) and a unit (ag_siUnits),
  ;; and nothing else.  nil when TEXT is not such a number.
  let( (s n (i 1) (digits 0) j num suffix ln lu head (val nil))
    s = if( stringp(text) then ag_strip(text) else "")
    n = strlen(s)
    when( and(i <= n member(substring(s i 1) list("+" "-"))) i = i + 1)
    while( and(i <= n member(substring(s i 1) ag_digits))
      i = i + 1
      digits = digits + 1)
    when( and(i <= n substring(s i 1) == ".")
      i = i + 1
      while( and(i <= n member(substring(s i 1) ag_digits))
        i = i + 1
        digits = digits + 1))
    ;; An exponent only when digits follow the e: "1e" is a 1 and a unit e.
    when( and(digits > 0 i <= n member(substring(s i 1) list("e" "E")))
      j = i + 1
      when( and(j <= n member(substring(s j 1) list("+" "-"))) j = j + 1)
      when( and(j <= n member(substring(s j 1) ag_digits))
        while( and(j <= n member(substring(s j 1) ag_digits)) j = j + 1)
        i = j))
    when( digits > 0
      num = car(errset(atof(substring(s 1 i - 1)) nil))
      suffix = if( i <= n then substring(s i n - i + 1) else "")
      when( numberp(num)
        cond(
          (suffix == "" val = num)
          (ag_siScale[suffix] val = num * ag_siScale[suffix])
          (t
           ;; A unit carries no scale of its own (5V, 100nF, 1.2um); a bare
           ;; m was read above as milli, never metres.
           foreach( unit ag_siUnits
             ln = strlen(suffix)
             lu = strlen(unit)
             when( and(null(val) ln >= lu substring(suffix ln - lu + 1 lu) == unit)
               head = if( ln == lu then "" else substring(suffix 1 ln - lu))
               cond(
                 (head == "" unless( unit == "m" val = num))
                 (ag_siScale[head] val = num * ag_siScale[head]))))))))
    val))

procedure( ag_sameValue(want got)
  ;; Does GOT, a value read back, hold the value WANT that was asked for?
  ;; The same text, or the same number to within 1e-6 of it: what the
  ;; laptop's check (verify.compare) accepts, and nothing else.
  let( (a b)
    cond(
      (!stringp(got) nil)
      (want == got t)
      (t
       a = ag_siNumber(want)
       b = ag_siNumber(got)
       and(a b
           if( or(a == 0.0 b == 0.0)
               then abs(a - b) < 1.0e-18
             else abs(a - b) / abs(a) < 1.0e-6))))))

procedure( ag_txPlan(id part)
  ;; Hold PART of transaction ID's plan for ag_txCommit: changes "instance
  ;; parameter value before", separated by ";".  Writes nothing.
  let( (held)
    held = ag_txPlans[id]
    foreach( c parseString(part ";") held = cons(c held))
    ag_txPlans[id] = held
    ag_emit(list(sprintf(nil "TXPLAN %s %d" id length(held))))))

procedure( ag_txAssign(inst param value)
  ;; Set INST's CDF parameter PARAM to VALUE and run its CDF callback, from
  ;; a fresh CDF, as ag_setParam does.  t if neither raised.
  let( (cdf p done cb)
    cdf = ag_safe('cdfGetInstCDF(inst))
    p = and(cdf ag_safe('cdfFindParamByName(cdf param)))
    when( p
      done = errset(p~>value = value nil)
      cb = ag_safe('getq(p 'callback))
      when( and(cb cb != "")
        cdfgData = cdf
        unless( errset(evalstring(cb) nil) done = nil)))
    and(done t)))

procedure( ag_txRead(inst param)
  ;; INST's CDF parameter PARAM as it is now, read from a fresh CDF the way
  ;; ag_getInst reads it (by name, among all its parameters); nil if none.
  let( (cdf v (found nil))
    cdf = ag_safe('cdfGetInstCDF(inst))
    when( cdf
      foreach( q cdf~>parameters
        when( ag_safe('getq(q 'name)) == param
          found = t
          v = ag_safe('getq(q 'value)))))
    and(found ag_strip(ag_str(v)))))

procedure( ag_txRow(kind ch asked verdict got)
  ;; One line of a transaction's answer: KIND (C for the commit's values, R
  ;; for the values put back), instance, parameter, the value before, the
  ;; value asked for, ok or differs, and the value read back, last.
  sprintf(nil "%s %s %s %s %s %s %s" kind nth(1 ch) nth(2 ch) nth(4 ch) asked verdict
          or(got "nil")))

procedure( ag_txUndo(lib cell view cv changes rows why)
  ;; Put back every value of a commit that cannot stand, in reverse order,
  ;; and read each back; if all are back, check and save the cell, so that
  ;; it ends as it began.  If one is not back, nothing is saved: the files
  ;; still hold the cell as it began, though the open cellview does not.
  let( (lines got back (allBack t) chk sv)
    foreach( ch reverse(changes)
      ag_log("txUndo" sprintf(nil "%s/%s %s.%s -> %s" lib cell nth(1 ch) nth(2 ch) nth(4 ch)))
      ag_txAssign(car(ch) nth(2 ch) nth(4 ch)))
    lines = list(strcat("why " why)
                 sprintf(nil "TX ROLLEDBACK %s/%s/%s %d" lib cell view length(changes)))
    foreach( row rows
      lines = cons(ag_txRow("C" car(row) nth(3 car(row))
                            if( caddr(row) then "ok" else "differs") cadr(row))
                   lines))
    foreach( ch changes
      got = ag_txRead(car(ch) nth(2 ch))
      back = ag_sameValue(nth(4 ch) got)
      unless( back allBack = nil)
      lines = cons(ag_txRow("R" ch nth(4 ch) if( back then "ok" else "differs") got) lines))
    if( allBack then
        progn(
          chk = errset(schCheck(cv) nil)
          sv = errset(dbSave(cv) nil)
          when( sv ag_markSaved(lib cell view cv))
          lines = cons(sprintf(nil "schCheck %s" if( chk then ag_str(car(chk)) else "raised"))
                       lines)
          ag_emit(reverse(cons(if( sv then "saved" else "dbSave FAILED") lines))))
      else
        ag_emit(reverse(cons(strcat("MIXED nothing was saved: the files hold the cell as it "
                                    "began, the open cellview does not")
                             lines))
                "ERR"))))

procedure( ag_txCommit(id lib cell view count @optional (part "") (failLast nil))
  ;; Apply transaction ID's parameter changes to LIB/CELL/VIEW in one call:
  ;; every one, or none.  The plan is what ag_txPlan holds for ID, then
  ;; PART: COUNT changes "instance parameter value before", separated by ";".
  ;;
  ;; Nothing is written (TX REFUSED) unless the plan has COUNT changes, so
  ;; no part went missing; every instance and CDF parameter exists; every
  ;; parameter still holds BEFORE, the value it had when the transaction
  ;; began, so nobody changed it since (STALE says which did); and the
  ;; cellview has no unsaved changes, so the one save carries no other edit.
  ;;
  ;; Then each value is set and its CDF callback run, in order, as
  ;; ag_setParam does.  Once all have run, every parameter is read back from
  ;; a fresh CDF, since a later callback can change an earlier value.  If
  ;; each holds what was asked (ag_sameValue), the cell is checked and saved
  ;; once: TX COMMITTED.  Otherwise, or if the save fails, every value is put
  ;; back (ag_txUndo): TX ROLLEDBACK.  FAILLAST, for skill_selftest only,
  ;; counts the last value as not taken, to test putting values back.
  let( (held plan cv insts fields inst cdf p now changes bad mod final rows got ok
        (allOk t) chk sv lines)
    held = ag_txPlans[id]
    ag_txPlans[id] = nil
    foreach( c parseString(part ";") held = cons(c held))
    plan = reverse(held)
    cond(
      (!ag_mayWrite(lib) ag_refuse(lib "commit a transaction"))
      (length(plan) != count
       ag_emit(list(sprintf(nil "TX REFUSED %s/%s/%s" lib cell view)
                    sprintf(nil "MISSING the plan has %d changes, not %d: a part of it was lost; nothing was written"
                            length(plan) count))
               "ERR"))
      (t
       cv = ag_open(lib cell view "a")
       when( cv
         insts = makeTable("ag_txInsts" nil)
         foreach( i cv~>instances when( i~>name insts[i~>name] = i))
         foreach( c plan
           fields = parseString(c " ")
           inst = and(length(fields) == 4 insts[car(fields)])
           cdf = and(inst ag_safe('cdfGetInstCDF(inst)))
           p = and(cdf ag_safe('cdfFindParamByName(cdf cadr(fields))))
           now = and(p ag_strip(ag_str(ag_safe('getq(p 'value)))))
           cond(
             (length(fields) != 4
              bad = cons(sprintf(nil "BAD not a change: %s" c) bad))
             (null(inst)
              bad = cons(sprintf(nil "BAD no instance %s in %s/%s" car(fields) lib cell) bad))
             (null(p)
              bad = cons(sprintf(nil "BAD instance %s has no CDF parameter %s"
                                 car(fields) cadr(fields))
                         bad))
             (now != nth(3 fields)
              bad = cons(sprintf(nil "STALE %s %s %s %s" car(fields) cadr(fields)
                                 nth(3 fields) now)
                         bad))
             (t
              changes = cons(list(inst car(fields) cadr(fields) caddr(fields) nth(3 fields))
                             changes))))
         changes = reverse(changes)
         final = car(reverse(changes))
         mod = errset(cv~>modifiedButNotSaved nil))
       cond(
         (null(cv)
          ag_emit(list(sprintf(nil "TX REFUSED %s/%s/%s" lib cell view)
                       sprintf(nil "BAD cannot open %s/%s/%s for edit" lib cell view))
                  "ERR"))
         (bad
          ag_emit(cons(sprintf(nil "TX REFUSED %s/%s/%s" lib cell view) reverse(bad)) "ERR"))
         (and(mod car(mod))
          ag_emit(list(sprintf(nil "TX REFUSED %s/%s/%s" lib cell view)
                       strcat("UNSAVED the cellview has unsaved changes; save or discard "
                              "them first, so that the one save carries no other edit"))
                  "ERR"))
         (ag_dryRun
          lines = list(sprintf(nil "TX DRYRUN %s/%s/%s %d" lib cell view length(changes)))
          foreach( ch changes
            lines = cons(ag_txRow("C" ch nth(3 ch) "dryrun" nth(4 ch)) lines))
          ag_emit(reverse(lines) "DRYRUN"))
         (t
          ag_log("txCommit" sprintf(nil "%s/%s/%s %d changes" lib cell view length(changes)))
          foreach( ch changes
            ag_log("txSet" sprintf(nil "%s/%s %s.%s -> %s" lib cell nth(1 ch) nth(2 ch) nth(3 ch)))
            ag_txAssign(car(ch) nth(2 ch) nth(3 ch)))
          foreach( ch changes
            got = ag_txRead(car(ch) nth(2 ch))
            ok = and(ag_sameValue(nth(3 ch) got) !and(failLast eq(ch final)))
            unless( ok allOk = nil)
            rows = cons(list(ch got ok) rows))
          rows = reverse(rows)
          if( allOk then
              progn(
                chk = errset(schCheck(cv) nil)
                sv = errset(dbSave(cv) nil)
                if( sv then
                    progn(
                      ag_markSaved(lib cell view cv)
                      lines = list(sprintf(nil "TX COMMITTED %s/%s/%s %d"
                                           lib cell view length(changes)))
                      foreach( row rows
                        lines = cons(ag_txRow("C" car(row) nth(3 car(row)) "ok" cadr(row))
                                     lines))
                      lines = cons(sprintf(nil "schCheck %s"
                                           if( chk then ag_str(car(chk)) else "raised"))
                                   lines)
                      ag_emit(reverse(cons("saved" lines))))
                  else
                    ag_txUndo(lib cell view cv changes rows "dbSave failed")))
            else
              ag_txUndo(lib cell view cv changes rows
                        "a value read back is not the one asked for"))))))))

procedure( ag_copyCell(srcLib srcCell dstLib @optional (dstCell nil))
  ;; Copy schematic and symbol into a scratch library so edits are safe.
  ;;
  ;; NOTE: dbCopyCellView's argument order has varied between releases.  The call
  ;; is errset-wrapped and its outcome reported, so a signature mismatch shows up
  ;; as a clear message rather than a half-finished copy.  Verify once against
  ;; your site's version -- docs/manual-test-checklist.md item 7.
  let( (target lines r cv)
    target = or(dstCell srcCell)
    if( !ag_mayWrite(dstLib) then
        ag_refuse(dstLib "copy a cell")
      else
        progn(
          lines = list(sprintf(nil "COPY %s/%s -> %s/%s" srcLib srcCell dstLib target))
          if( ag_dryRun then
              ag_emit(cons("DRYRUN no copy performed" lines) "DRYRUN")
            else
              progn(
                ag_log("copyCell"
                       sprintf(nil "%s/%s -> %s/%s" srcLib srcCell dstLib target))
                foreach( view list("schematic" "symbol")
                  cv = ag_open(srcLib srcCell view)
                  if( null(cv) then
                      lines = cons(sprintf(nil "%s: not present, skipped" view) lines)
                    else
                      progn(
                        r = errset(dbCopyCellView(cv dstLib target view) nil)
                        when( and(r car(r)) ag_markSaved(dstLib target view car(r)))
                        lines = cons(sprintf(nil "%s: %s" view
                                             if( r then "copied" else "FAILED")) lines))))
                ag_emit(reverse(lines))))))))

;; -------------------------------------------------------------- testbenches

procedure( ag_benchPin(inst termName)
  ;; Centre of the pin on INST's terminal TERMNAME, in the cellview's own
  ;; coordinates, or nil when the master has no such terminal.
  let( (term pin bb)
    foreach( tm inst~>master~>terminals
      when( tm~>name == termName term = tm))
    pin = if( term then car(term~>pins) else nil)
    bb = if( pin then pin~>fig~>bBox else nil)
    if( bb then centerBox(dbTransformBBox(bb inst~>transform)) else nil)))

procedure( ag_benchStub(cv inst termName net)
  ;; A short wire from the pin, away from the body, labelled NET at its end.
  ;; Labels carry the connectivity, so no route is drawn between instances,
  ;; and schCheck treats a label exactly as it would a wire.
  ;; No negative literal follows a word here: SKILL reads "then -0.25" as a
  ;; subtraction.
  let( (pt bb cx cy dx dy sx sy far wires lab)
    pt = ag_benchPin(inst termName)
    if( null(pt) then
        nil
      else
        progn(
          bb = inst~>bBox
          cx = (xCoord(lowerLeft(bb)) + xCoord(upperRight(bb))) / 2.0
          cy = (yCoord(lowerLeft(bb)) + yCoord(upperRight(bb))) / 2.0
          dx = xCoord(pt) - cx
          dy = yCoord(pt) - cy
          sx = 0.0
          sy = 0.0
          if( abs(dx) >= abs(dy) then
              sx = if( dx < 0 then 0.0 - 0.25 else 0.25)
            else
              sy = if( dy < 0 then 0.0 - 0.25 else 0.25))
          far = list(plus(xCoord(pt) sx) plus(yCoord(pt) sy))
          wires = errset(schCreateWire(cv "draw" "full" list(pt far) 0.0625 0.0625 0.0) nil)
          wires = if( wires then car(wires) else nil)
          lab = if( wires then
                    errset(schCreateWireLabel(cv car(wires) far net "lowerCenter"
                                              "R0" "stick" 0.0625 nil) nil)
                  else
                    nil)
          and(wires lab t)))))

procedure( ag_buildBench(lib cell insts params nets path)
  ;; The writing half of ag_makeBench. Every check has passed by now.
  let( (cv master inst byName (x 0.0) (row 0.0) (made 0) (setp 0) (wired 0)
        bad p cdf chk sv lines bb)
    cv = car(errset(dbOpenCellViewByType(lib cell "schematic" "schematic" "w") nil))
    if( null(cv) then
        ag_emit(list(sprintf(nil "cannot create %s/%s/schematic" lib cell)) "ERR")
      else
        progn(
          ag_log("makeBench" sprintf(nil "%s/%s from %s" lib cell path))
          byName = makeTable("ag_bench" nil)
          ;; The first instance is the block under test, at the origin; the
          ;; sources go in a row below it, spaced by their own widths.
          foreach( spec insts
            master = ag_open(cadr(spec) caddr(spec) cadddr(spec))
            inst = if( master then
                       car(errset(dbCreateInst(cv master car(spec) list(x row) "R0") nil))
                     else
                       nil)
            if( null(inst) then
                bad = cons(sprintf(nil "could not place %s (%s/%s/%s)" car(spec)
                                   cadr(spec) caddr(spec) cadddr(spec)) bad)
              else
                progn(
                  made = made + 1
                  byName[car(spec)] = inst
                  bb = inst~>bBox
                  if( made == 1 then
                      progn(
                        row = yCoord(lowerLeft(bb)) - 2.0
                        x = xCoord(lowerLeft(bb)))
                    else
                      x = xCoord(upperRight(bb)) + 1.0))))
          foreach( spec params
            inst = byName[car(spec)]
            cdf = if( inst then ag_safe('cdfGetInstCDF(inst)) else nil)
            p = if( cdf then ag_safe('cdfFindParamByName(cdf cadr(spec))) else nil)
            if( and(p errset(p~>value = caddr(spec) nil)) then
                setp = setp + 1
              else
                bad = cons(sprintf(nil "could not set %s.%s" car(spec) cadr(spec)) bad)))
          foreach( spec nets
            inst = byName[car(spec)]
            if( and(inst ag_benchStub(cv inst cadr(spec) caddr(spec))) then
                wired = wired + 1
              else
                bad = cons(sprintf(nil "could not connect %s.%s to %s"
                                   car(spec) cadr(spec) caddr(spec)) bad)))
          chk = errset(schCheck(cv) nil)
          sv = errset(dbSave(cv) nil)
          errset(dbClose(cv) nil)
          lines = list(
            sprintf(nil "BENCH %s/%s" lib cell)
            sprintf(nil "instances %d of %d" made length(insts))
            sprintf(nil "parameters %d of %d" setp length(params))
            sprintf(nil "connections %d of %d" wired length(nets))
            sprintf(nil "schCheck %s" if( chk then ag_str(car(chk)) else "raised"))
            if( sv then "saved" else "dbSave FAILED"))
          foreach( b reverse(bad)
            lines = append1(lines sprintf(nil "problem: %s" b)))
          ag_emit(lines if( or(bad null(sv)) then "ERR" else "OK"))))))

procedure( ag_makeBench(path)
  ;; Build a testbench schematic from a bench file written by the server.
  ;;
  ;; The file is data and is never evaluated: one BENCH line, then INST,
  ;; PARAM and NET lines of whitespace-separated words. The bench goes into a
  ;; scratch library only, and a cellview that already exists is never
  ;; overwritten; trying again means a new name. Forms handed to ag_safe here
  ;; must not use the names form or r, which ag_safe binds itself.
  let( (port line words kind lib cell insts params nets)
    port = infile(simplifyFilename(path))
    if( null(port) then
        ag_emit(list(sprintf(nil "cannot read bench file %s" path)) "ERR")
      else
        progn(
          while( gets(line port)
            words = parseString(line " \t\n")
            kind = car(words)
            cond(
              (equal(kind "BENCH") setq(lib cadr(words)) setq(cell caddr(words)))
              (equal(kind "INST") setq(insts cons(cdr(words) insts)))
              (equal(kind "PARAM") setq(params cons(cdr(words) params)))
              (equal(kind "NET") setq(nets cons(cdr(words) nets)))))
          close(port)
          insts = reverse(insts)
          params = reverse(params)
          nets = reverse(nets)
          cond(
            (or(null(lib) null(cell) null(insts))
             ag_emit(list(sprintf(nil "bench file %s has no BENCH or INST lines" path))
                     "ERR"))
            (null(ag_mayWrite(lib))
             ag_refuse(lib "build a testbench"))
            (ddGetObj(lib cell "schematic")
             ag_emit(list(sprintf(nil "%s/%s/schematic already exists" lib cell)
                          "nothing was overwritten; build the bench under a new name")
                     "ERR"))
            (ag_dryRun
             ag_emit(list(sprintf(nil "DRYRUN would build %s/%s: %d instances, %d parameters, %d connections"
                                  lib cell length(insts) length(params) length(nets)))
                     "DRYRUN"))
            (t
             ag_buildBench(lib cell insts params nets path)))))))

procedure( ag_cellNum(word)
  ;; A coordinate from a build file: a number, or nil for "-".
  if( equal(word "-") then nil else atof(word)))

procedure( ag_cellLoc(xw yw defX defY)
  ;; The given point, or the default one when either coordinate is "-".
  let( (x y)
    x = ag_cellNum(xw)
    y = ag_cellNum(yw)
    if( and(x y) then list(x y) else list(defX defY))))

procedure( ag_buildCell(lib cell insts params nets pins wantSym path)
  ;; The writing half of ag_makeCell. Every check has passed by now.
  ;; An INST spec is (name lib cell view x y orient); a PIN spec is
  ;; (net direction x y). Forms handed to ag_safe here must not use the
  ;; names form or r, which ag_safe binds itself.
  let( (cv master inst byName (x 0.0) (made 0) (setp 0) (wired 0) (pinned 0)
        bad p cdf chk sv lines bb pinCell pinMaster symRes pinX pinY)
    cv = car(errset(dbOpenCellViewByType(lib cell "schematic" "schematic" "w") nil))
    if( null(cv) then
        ag_emit(list(sprintf(nil "cannot create %s/%s/schematic" lib cell)) "ERR")
      else
        progn(
          ag_log("makeCell" sprintf(nil "%s/%s from %s" lib cell path))
          byName = makeTable("ag_cell" nil)
          foreach( spec insts
            master = ag_open(nth(1 spec) nth(2 spec) nth(3 spec))
            inst = if( master then
                       car(errset(dbCreateInst(cv master car(spec)
                                               ag_cellLoc(nth(4 spec) nth(5 spec) x 0.0)
                                               nth(6 spec)) nil))
                     else
                       nil)
            if( null(inst) then
                bad = cons(sprintf(nil "could not place %s (%s/%s/%s)" car(spec)
                                   nth(1 spec) nth(2 spec) nth(3 spec)) bad)
              else
                progn(
                  made = made + 1
                  byName[car(spec)] = inst
                  bb = inst~>bBox
                  x = xCoord(upperRight(bb)) + 1.0)))
          foreach( spec params
            inst = byName[car(spec)]
            cdf = if( inst then ag_safe('cdfGetInstCDF(inst)) else nil)
            p = if( cdf then ag_safe('cdfFindParamByName(cdf cadr(spec))) else nil)
            if( and(p errset(p~>value = caddr(spec) nil)) then
                setp = setp + 1
              else
                bad = cons(sprintf(nil "could not set %s.%s" car(spec) cadr(spec)) bad)))
          foreach( spec nets
            inst = byName[car(spec)]
            if( and(inst ag_benchStub(cv inst cadr(spec) caddr(spec))) then
                wired = wired + 1
              else
                bad = cons(sprintf(nil "could not connect %s.%s to %s"
                                   car(spec) cadr(spec) caddr(spec)) bad)))
          foreach( spec pins
            pinCell = cond(
              (equal(cadr(spec) "input") "ipin")
              (equal(cadr(spec) "output") "opin")
              (t "iopin"))
            pinMaster = ag_open("basic" pinCell "symbol")
            ;; Pins without a place go in a column to the left, one under another.
            pinX = 0.0 - 2.0
            pinY = 0.0 - 0.5 * pinned
            p = if( pinMaster then
                    car(errset(schCreatePin(cv pinMaster car(spec) cadr(spec) nil
                                            ag_cellLoc(nth(2 spec) nth(3 spec) pinX pinY)
                                            "R0") nil))
                  else
                    nil)
            if( p then
                pinned = pinned + 1
              else
                bad = cons(sprintf(nil "could not place pin %s" car(spec)) bad)))
          chk = errset(schCheck(cv) nil)
          sv = errset(dbSave(cv) nil)
          errset(dbClose(cv) nil)
          symRes = cond(
            (null(wantSym) "symbol not asked for")
            (null(sv) "symbol not made: the schematic did not save")
            (errset(schViewToView(lib cell lib cell "schematic" "symbol"
                                  "schSchemToPinList" "schPinListToSymbol") nil)
             "symbol made")
            (t "symbol FAILED"))
          lines = list(
            sprintf(nil "CELL %s/%s" lib cell)
            sprintf(nil "instances %d of %d" made length(insts))
            sprintf(nil "parameters %d of %d" setp length(params))
            sprintf(nil "connections %d of %d" wired length(nets))
            sprintf(nil "pins %d of %d" pinned length(pins))
            sprintf(nil "schCheck %s" if( chk then ag_str(car(chk)) else "raised"))
            if( sv then "saved" else "dbSave FAILED")
            symRes)
          foreach( b reverse(bad)
            lines = append1(lines sprintf(nil "problem: %s" b)))
          ag_emit(lines if( or(bad null(sv) equal(symRes "symbol FAILED")) then
                            "ERR" else "OK"))))))

procedure( ag_makeCell(path)
  ;; Build a schematic from a manifest's build file, written by the server.
  ;;
  ;; The file is data and is never evaluated: CELL and SYMBOL lines, then
  ;; INST, PARAM, NET and PIN lines of whitespace-separated words. The cell
  ;; goes into an allowlisted library only, and a schematic or symbol that
  ;; already exists is never overwritten; trying again means a new name.
  let( (port line words kind lib cell wantSym insts params nets pins)
    port = infile(simplifyFilename(path))
    if( null(port) then
        ag_emit(list(sprintf(nil "cannot read build file %s" path)) "ERR")
      else
        progn(
          while( gets(line port)
            words = parseString(line " \t\n")
            kind = car(words)
            cond(
              (equal(kind "CELL") setq(lib cadr(words)) setq(cell caddr(words)))
              (equal(kind "SYMBOL") setq(wantSym equal(cadr(words) "yes")))
              (equal(kind "INST") setq(insts cons(cdr(words) insts)))
              (equal(kind "PARAM") setq(params cons(cdr(words) params)))
              (equal(kind "NET") setq(nets cons(cdr(words) nets)))
              (equal(kind "PIN") setq(pins cons(cdr(words) pins)))))
          close(port)
          insts = reverse(insts)
          params = reverse(params)
          nets = reverse(nets)
          pins = reverse(pins)
          cond(
            (or(null(lib) null(cell) null(insts))
             ag_emit(list(sprintf(nil "build file %s has no CELL or INST lines" path))
                     "ERR"))
            (null(ag_mayWrite(lib))
             ag_refuse(lib "create a schematic"))
            (ddGetObj(lib cell "schematic")
             ag_emit(list(sprintf(nil "%s/%s/schematic already exists" lib cell)
                          "nothing was overwritten; build it under a new name")
                     "ERR"))
            (and(wantSym ddGetObj(lib cell "symbol"))
             ag_emit(list(sprintf(nil "%s/%s/symbol already exists" lib cell)
                          "nothing was overwritten; build it under a new name")
                     "ERR"))
            (ag_dryRun
             ag_emit(list(sprintf(nil "DRYRUN would build %s/%s: %d instances, %d parameters, %d connections, %d pins"
                                  lib cell length(insts) length(params) length(nets)
                                  length(pins)))
                     "DRYRUN"))
            (t
             ag_buildCell(lib cell insts params nets pins wantSym path)))))))

;; --------------------------------------------------------------- simulation

procedure( ag_runOcean(script @optional (logFile nil))
  ;; Start OCEAN in the background and return immediately.
  ;;
  ;; Running a simulation inside the CIW would block the only input channel we have
  ;; for as long as the sim takes, and a blocked CIW looks exactly like a crashed
  ;; one from the far end of a VNC link.  So it is detached, and ag_cat on the log
  ;; is how progress gets followed.
  let( (lf cmd)
    lf = or(logFile strcat(ag_home "/ocean.log"))
    cmd = sprintf(nil "( ocean -nograph -replay %s > %s 2>&1 ; echo AG_OCEAN_DONE >> %s ) &"
                  simplifyFilename(script) lf lf)
    if( ag_dryRun then
        ag_emit(list("DRYRUN would run:" cmd) "DRYRUN")
      else
        progn(
          ag_log("ocean" cmd)
          errset(system(cmd) nil)
          ag_emit(list(sprintf(nil "OCEAN started, log %s" lf)
                       "poll it with ag_cat; the log ends with AG_OCEAN_DONE"))))))

;; ------------------------------------------------------------------ viewers

procedure( ag_startViewer(@optional (title "AGENT_OUT") (font "Monospace")
                          (size 14) (geometry "116x44+40+40"))
  ;; Open the window that displays the output file.
  ;;
  ;; 'watch' redraws without clearing between frames, which avoids the flicker
  ;; that would otherwise land a screenshot on a blank screen.  Where watch is
  ;; missing a plain clear/cat/sleep loop does the same job.
  let( (cmd)
    cmd = sprintf(nil
            strcat("( if command -v watch > /dev/null 2>&1 ; then "
                   "xterm -T %s -fa '%s' -fs %d -geometry %s -bg black -fg white "
                   "-e watch -t -n1 cat %s ; else "
                   "xterm -T %s -fa '%s' -fs %d -geometry %s -bg black -fg white "
                   "-e sh -c 'while true ; do clear ; cat %s ; sleep 1 ; done' ; fi ) &")
            title font size geometry ag_outFile
            title font size geometry ag_outFile)
    ag_log("viewer" cmd)
    errset(system(cmd) nil)
    ag_emit(list(sprintf(nil "viewer %s started on %s" title ag_outFile)))))

procedure( ag_startPixel(@optional (title "AGENT_PX") (size 7) (geometry "200x52+0+0"))
  ;; Open the window used by the exact pixel channel.
  ;;
  ;; A small font is wanted here, not a readable one: every character cell carries
  ;; four bits, so a smaller cell means more bytes per screenshot.
  let( (cmd)
    cmd = sprintf(nil
            strcat("( xterm -T %s -fa 'Monospace' -fs %d -geometry %s "
                   "-bg black -fg white -b 0 -sb -e sh ) &")
            title size geometry)
    ag_log("pixel" cmd)
    errset(system(cmd) nil)
    ag_emit(list(sprintf(nil "pixel window %s started" title)
                 "calibrate it from the laptop with calibrate_pixel_channel"))))

procedure( ag_setWriteLibs(libs)
  ;; Replace the scratch allowlist.  Deliberately explicit, and logged.
  ag_writeLibs = if( listp(libs) then libs else list(libs))
  ag_log("writeLibs" ag_str(ag_writeLibs))
  ag_emit(list(sprintf(nil "write allowlist is now %s" ag_str(ag_writeLibs)))))

procedure( ag_setDryRun(flag)
  ag_dryRun = flag
  ag_log("dryRun" ag_str(flag))
  ag_emit(list(sprintf(nil "dry run is now %s" ag_str(ag_dryRun)))))

;; ------------------------------------------------------------------ relay
;;
;; SKILL over SSH, with nothing listening on this machine.  ag_relayStart()
;; starts ag_relay.sh as a child of this Virtuoso (ipcBeginProcess).  The
;; helper passes each request from a named pipe in ag_home/relay (mode 600:
;; only this account can open it) to ag_relayData, and carries the answer
;; back.  A request is exactly the line Bifrost would otherwise have typed,
;; an ag_rq call with its checksum, and is evaluated through ag_rq; any other
;; line is refused.  Every line of the answer goes back at once, so a long
;; result needs no paging.  No port is opened.

unless( boundp('ag_relayChild) ag_relayChild = nil)
ag_relayBuf = ""
ag_status = "OK"

procedure( ag_relayStart()
  let( (cmd)
    if( and(ag_relayChild ag_safe('ipcIsAliveProcess(ag_relayChild))) then
        ag_emit(list("RELAY already running"))
      else
        progn(
          ag_relayBuf = ""
          cmd = sprintf(nil "sh %s/ag_relay.sh serve" ag_home)
          ag_log("relay" cmd)
          ag_relayChild = ag_safe('ipcBeginProcess(cmd "" 'ag_relayData
                                                    'ag_relayErr 'ag_relayDone))
          if( ag_relayChild then
              ag_emit(list("RELAY started"))
            else
              ag_emit(list("RELAY could not start ag_relay.sh") "ERR"))))
    t))

procedure( ag_relayStop()
  when( ag_relayChild
    ag_log("relay" "stop")
    ag_safe('ipcKillProcess(ag_relayChild))
    ag_relayChild = nil)
  ag_emit(list("RELAY stopped")))

procedure( ag_relayData(child data)
  ;; The helper's output: requests, one per line, possibly in pieces.
  let( (rest pos line)
    ag_relayBuf = strcat(ag_relayBuf data)
    rest = index(ag_relayBuf "\n")
    while( rest
      pos = strlen(ag_relayBuf) - strlen(rest)
      line = if( pos > 0 then substring(ag_relayBuf 1 pos) else "")
      ag_relayBuf = if( strlen(rest) > 1 then substring(rest 2) else "")
      ag_relayServe(child line)
      rest = index(ag_relayBuf "\n"))
    t))

procedure( ag_relayServe(child line)
  ;; Only a checksummed call is evaluated, exactly as a typed one would be:
  ;; ag_rq, or a batch of them in one call, ag_rqMany.
  if( or(and(strlen(line) > 7 substring(line 1 6) == "ag_rq(")
         and(strlen(line) > 11 substring(line 1 10) == "ag_rqMany(")) then
      progn(
        ag_status = "ERR"
        ag_lines = list("relay: the call raised before it answered")
        errset(evalstring(line) nil))
    else
      progn(
        ag_lines = list("relay: refused a line that is not an ag_rq or ag_rqMany call")
        ag_status = "ERR"))
  ag_relayReply(child))

procedure( ag_relayReply(child)
  ;; The answer: a header, every line, an end marker; written in pieces of a
  ;; few kilobytes rather than a line at a time.
  let( (chunk)
    chunk = sprintf(nil "AGRS %s %s %d\n" ag_curTok ag_status length(ag_lines))
    foreach( line ag_lines
      chunk = strcat(chunk line "\n")
      when( strlen(chunk) > 4000
        ipcWriteProcess(child chunk)
        chunk = ""))
    ipcWriteProcess(child strcat(chunk sprintf(nil "AGEND %s\n" ag_curTok)))
    t))

procedure( ag_relayErr(child data)
  ag_log("relay" data))

procedure( ag_relayDone(child status)
  ag_log("relay" sprintf(nil "helper ended %L" status))
  ag_relayChild = nil)

;; Announce readiness through the normal channel, so that loading this file is
;; itself observable from the laptop.
ag_curTok = "load"
ag_emit(list(
  sprintf(nil "agent.il %s loaded" ag_version)
  sprintf(nil "out=%s" ag_outFile)
  sprintf(nil "log=%s" ag_logFile)
  sprintf(nil "page=%dx%d writeLibs=%s dryRun=%s"
          ag_pageLines ag_pageCols ag_str(ag_writeLibs) ag_str(ag_dryRun))))
