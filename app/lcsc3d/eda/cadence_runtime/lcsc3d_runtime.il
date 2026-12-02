; LCSC3D package-symbol runtime. Load in an open package-symbol drawing.
; Format 1 uses millimeters, Y up, and unrotated padstack dimensions.
; Run the hardware test package again after changing this file.
(setq lcsc3dRuntimeVersion "1")

(procedure (lcsc3dFail code detail)
  (printf "LCSC3D_ERR %s %s\n" code detail)
  (error "LCSC3D: %s %s\n" code detail))

(procedure (lcsc3dRequire result code detail)
  ; errset returns nil on an exception and (nil) on a nil result.
  (unless (car result)
    (lcsc3dFail code detail))
  (car result))

(procedure (lcsc3dSection data key)
  (let ((section (assoc key (cdr (cdr (cdr data))))))
    (unless section
      (lcsc3dFail "missing_section" (caddr data)))
    (cdr section)))

(procedure (lcsc3dSetDrawing units extents PsmName)
  (let ((actual nil) (box nil))
    (setq actual
      (errset
        (let ((ignored (axlDBChangeDesignUnits (car units) (cadr units))))
          (axlDBGetDesignUnits))))
    (unless (and (equal (car (car actual)) (car units))
                 (equal (cadr (car actual)) (cadr units)))
      (lcsc3dFail "units_failed" PsmName))
    (printf "LCSC3D_OK units %s\n" PsmName)
    (setq box (list (list (car extents) (cadr extents))
                    (list (caddr extents) (nth 3 extents))))
    (lcsc3dRequire (errset (axlDBChangeDesignExtents box)) "extents_failed" PsmName)
    (printf "LCSC3D_OK extents %s\n" PsmName)))

(procedure (lcsc3dMakeDrill drill)
  (cond
    ((null drill) nil)
    ((eq (car drill) 'CIRCLE_DRILL)
      (make_axlPadStackDrill ?holeType 'CIRCLE_DRILL
        ?plating (cadr drill) ?drillDiameter (caddr drill)))
    ((eq (car drill) 'OVAL_SLOT)
      (make_axlPadStackDrill ?holeType 'OVAL_SLOT
        ?plating (cadr drill) ?slotSize (list (caddr drill) (nth 3 drill))))
    (t (error "Unknown LCSC3D drill type\n"))))

; See Cadence, Padstacks and Allegro SKILL, for the internal-layer spelling.
; The oblong figure names are also used by MIT jlc2cadence (ccf-ref).
(procedure (lcsc3dMakePad row)
  (let ((layer (car row)))
    (when (equal layer "DEFAULT_INTERNAL")
      (setq layer "DEFAULT INTERNAL"))
    (make_axlPadStackPad ?layer layer ?type (cadr row) ?figure (caddr row)
      ?figureSize (list (nth 3 row) (nth 4 row))
      ?offset (list (nth 5 row) (nth 6 row)))))

(procedure (lcsc3dCreatePadstack entry)
  (let ((stackName (car entry)) (drill nil) (pads nil) (pad nil))
    (when (cadr entry)
      (setq drill (lcsc3dRequire (errset (lcsc3dMakeDrill (cadr entry)))
                               "drill_failed" stackName)))
    (foreach row (caddr entry)
      (setq pad (lcsc3dRequire (errset (lcsc3dMakePad row)) "pad_failed" stackName))
      (setq pads (cons pad pads)))
    (lcsc3dRequire (errset (axlDBCreatePadStack stackName drill (reverse pads) t))
                   "padstack_failed" stackName)
    (lcsc3dRequire (errset (axlPadstackToDisk stackName stackName))
                   "padstack_disk_failed" stackName)
    (printf "LCSC3D_OK padstack %s\n" stackName)))

(procedure (lcsc3dCreatePin entry)
  (let ((pinNumber (car entry)) (stackName (cadr entry)) (pinText nil) (detail nil))
    (setq detail (if pinNumber (sprintf nil "%L %s" pinNumber stackName) stackName))
    (when pinNumber
      (setq pinText
        (lcsc3dRequire
          (errset (make_axlPinText ?number pinNumber ?offset (list 0 0)
                    ?text (make_axlTextOrientation ?textBlock "1" ?justify "center")))
          "pin_text_failed" detail)))
    (lcsc3dRequire
      (errset (axlDBCreatePin stackName (list (caddr entry) (nth 3 entry)) pinText (nth 4 entry)))
      "pin_failed" detail)
    (printf "LCSC3D_OK pin %s\n" detail)))

(procedure (lcsc3dPath points width closePath)
  (let ((path (axlPathStart (list (car points) (cadr points)) width))
        (lastPoint (cadr points)))
    (unless path
      (error "Cannot start LCSC3D path\n"))
    (foreach point (cdr (cdr points))
      (setq path (axlPathLine path width point))
      (unless path
        (error "Cannot extend LCSC3D path\n"))
      (setq lastPoint point))
    (when (and closePath (null (equal lastPoint (car points))))
      (setq path (axlPathLine path width (car points)))
      (unless path
        (error "Cannot close LCSC3D path\n")))
    path))

(procedure (lcsc3dCreateShape layer filled points)
  (let ((shape nil))
    (setq shape
      (lcsc3dRequire
        (errset (car (axlDBCreateShape (lcsc3dPath points 0 t) filled layer)))
        "shape_failed" layer))
    (printf "LCSC3D_OK shape %s\n" layer)
    shape))

(procedure (lcsc3dCreateLine entry)
  (let ((layer (car entry)))
    (lcsc3dRequire
      (errset (axlDBCreatePath (lcsc3dPath (cdr (cdr entry)) (cadr entry) nil) layer))
      "line_failed" layer)
    (printf "LCSC3D_OK line %s\n" layer)))

(procedure (lcsc3dSetHeight shape property height)
  (let ((value (sprintf nil "%f MM" height)))
    (lcsc3dRequire (errset (axlDBAddProp (list shape) (list property value)))
                   "property_failed" property)
    (printf "LCSC3D_OK property %s\n" property)))

(procedure (lcsc3dPlaceBound entry)
  (let ((xmin (car entry)) (ymin (cadr entry)) (xmax (caddr entry))
        (ymax (nth 3 entry)) (heightMax (nth 4 entry)) (heightMin (nth 5 entry))
        (shape nil))
    ; Supply explicit millimeters so height is independent of units.dat.
    (setq shape (lcsc3dCreateShape "PACKAGE GEOMETRY/PLACE_BOUND_TOP" t
                  (list (list xmin ymin) (list xmax ymin)
                        (list xmax ymax) (list xmin ymax))))
    (when heightMax
      (lcsc3dSetHeight shape "PACKAGE_HEIGHT_MAX" heightMax))
    (when heightMin
      (lcsc3dSetHeight shape "PACKAGE_HEIGHT_MIN" heightMin))))

(procedure (lcsc3dCreateText entry)
  (let ((layer (car entry)) (orientation nil))
    (setq orientation
      (lcsc3dRequire
        (errset (make_axlTextOrientation ?rotation (nth 4 entry) ?textBlock (nth 5 entry)
                  ?justify (nth 6 entry) ?mirrored (nth 7 entry)))
        "text_orientation_failed" layer))
    (lcsc3dRequire
      (errset (axlDBCreateText (cadr entry) (list (caddr entry) (nth 3 entry)) orientation layer nil))
      "text_failed" layer)
    (printf "LCSC3D_OK text %s\n" layer)))

(procedure (lcsc3dMapStep entry PsmName)
  (let ((stepFile (car entry)) (result nil))
    (if stepFile
      (let ()
        (setq result
          (errset (axlStepSet 'primary nil stepFile
                    (list 'offset_x (cadr entry) 'offset_y (caddr entry) 'offset_z (nth 3 entry)
                          'rotation_x (nth 4 entry) 'rotation_y (nth 5 entry) 'rotation_z (nth 6 entry)))))
        (if (car result)
          (printf "LCSC3D_OK step_map %s\n" PsmName)
          (printf "LCSC3D_WARN step_map_failed %s\n" PsmName)))
      (printf "LCSC3D_OK step_skipped %s\n" PsmName))))

(procedure (lcsc3dSavePackage PsmName)
  (lcsc3dRequire (errset (axlSaveDesign ?mode "nocheck" ?noConfirm t ?writeModel t))
                 "save_failed" PsmName)
  (printf "LCSC3D_OK save %s\n" PsmName)
  (if (car (errset (axlCompileSymbol ?symbol PsmName ?silent t ?silentOnOverwrite t)))
    (printf "LCSC3D_OK compile %s\n" PsmName)
    (printf "LCSC3D_WARN compile_failed %s\n" PsmName)))

(procedure (lcsc3dBuildPackage data)
  (let ((PsmName nil))
    (unless (and (eq (car data) 'lcsc3d_package) (stringp (caddr data)))
      (lcsc3dFail "bad_header" "lcsc3d_package"))
    (setq PsmName (caddr data))
    (unless (eq (cadr data) 1)
      (lcsc3dFail "unsupported_format" PsmName))
    ; Check the complete section set before modifying the drawing.
    (foreach key '(units extents padstacks pins shapes lines texts place_bound step)
      (lcsc3dSection data key))
    (printf "LCSC3D_OK begin %s runtime=%s\n" PsmName lcsc3dRuntimeVersion)
    (lcsc3dSetDrawing (lcsc3dSection data 'units) (lcsc3dSection data 'extents) PsmName)
    (foreach stack (lcsc3dSection data 'padstacks)
      (lcsc3dCreatePadstack stack))
    (foreach pin (lcsc3dSection data 'pins)
      (lcsc3dCreatePin pin))
    (foreach shape (lcsc3dSection data 'shapes)
      (lcsc3dCreateShape (car shape) (cadr shape) (cdr (cdr shape))))
    (foreach line (lcsc3dSection data 'lines)
      (lcsc3dCreateLine line))
    (lcsc3dPlaceBound (lcsc3dSection data 'place_bound))
    (foreach textRow (lcsc3dSection data 'texts)
      (lcsc3dCreateText textRow))
    (lcsc3dMapStep (lcsc3dSection data 'step) PsmName)
    (lcsc3dSavePackage PsmName)
    (printf "LCSC3D_OK complete %s\n" PsmName)
    t))
