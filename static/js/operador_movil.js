/* App del operador logístico (Ceiba ERP · Go Just In Time).
   Una acción por pantalla: «Escanear» y luego «Confirmar». Verde con sonido y vibración si está bien; rojo con el
   motivo si no. La cámara de la foto se abre sola cuando el paso la pide. Si el QR no se lee, se elige de una lista
   corta. Sin señal, todo se guarda en el teléfono (IndexedDB) y se envía solo al volver la conexión. */
(function () {
  'use strict';
  var D = JSON.parse(document.getElementById('datos-app').textContent);
  var $ = function (id) { return document.getElementById(id); };
  var MAX_LADO = 1600;
  var estado = { paso: null, qr: '', id: null, foto: null, fotos: [], gps: null, info: null, destino: '', sol: null, dest: null, fin: false };

  // ---------------------------------------------------------------- pantallas
  function ir(id) {
    if (id === 'p-inicio') { $('cabecera').textContent = 'Operador logístico'; cargarSolicitudes(); }
    if (id === 'p-tareas') $('cabecera').textContent = 'Otras tareas';
    document.querySelectorAll('.pantalla').forEach(function (p) { p.classList.toggle('activa', p.id === id); });
    window.scrollTo(0, 0);
  }
  document.querySelectorAll('[data-ir]').forEach(function (b) {
    b.addEventListener('click', function () { ir(b.getAttribute('data-ir')); });
  });
  document.querySelectorAll('[data-volver]').forEach(function (b) {
    b.addEventListener('click', function () { detenerCamara(); ir(estado.paso === 'RECOJO' ? 'p-inicio' : 'p-tareas'); });
  });
  $('a-solicitudes').addEventListener('click', function () { ir('p-inicio'); });

  // v1.117.27: «Otras tareas» es un menú aparte; lo primero es elegir la solicitud de recojo
  D.pasos.forEach(function (p) {
    var b = document.createElement('button');
    b.className = 'grande'; b.type = 'button'; b.textContent = p.nombre;
    b.addEventListener('click', function () { elegirPaso(p); });
    $('pasos').appendChild(b);
  });

  function elegirPaso(p) {
    estado.paso = p.clave; estado.sol = null; estado.dest = null; estado.fin = false;
    $('titulo-paso').textContent = p.nombre;
    $('cabecera').textContent = p.nombre;
    pintarTerminar(null);
    cargarLista(p.clave);
    ir('p-escanear');
  }

  // ---------------------------------------------------------------- v1.117.27: mis solicitudes de recojo
  function pintarSolicitudes(lista) {
    var cont = $('solicitudes'); cont.innerHTML = '';
    if (!lista.length) {
      var p = document.createElement('p'); p.className = 'nota';
      p.textContent = 'No tiene solicitudes de recojo hoy.'; cont.appendChild(p);
    }
    lista.forEach(function (s) {
      // v1.117.48: salen todas las del día; lo que cambia es el estado (En espera / Recepcionado)
      var b = document.createElement(s.recepcionada ? 'div' : 'button');
      b.className = 'item' + (s.recepcionada ? ' hecha' : '');
      if (!s.recepcionada) b.type = 'button';
      var e = document.createElement('span');
      e.className = 'estado-sol ' + (s.recepcionada ? 'recepcionado' : 'espera');
      e.textContent = s.recepcionada ? 'Recepcionado' + (s.hora ? ' · ' + s.hora : '') : 'En espera';
      b.appendChild(e);
      var t = document.createElement('b'); t.className = 'sol';
      t.textContent = (s.parada ? s.parada + '. ' : '') + s.cliente; b.appendChild(t);
      var l1 = document.createElement('small');
      l1.textContent = [s.almacen, s.distrito, s.bultos + ' bulto(s)'].filter(Boolean).join(' · '); b.appendChild(l1);
      if (s.contacto) { var l2 = document.createElement('small'); l2.textContent = s.contacto; b.appendChild(l2); }
      var l3 = document.createElement('small');
      l3.className = 'avance' + (s.recogidas ? '' : ' cero');
      l3.textContent = s.numero + ' · ' + textoAvance(s); b.appendChild(l3);
      if (!s.recepcionada) b.addEventListener('click', function () { elegirSolicitud(s); });
      cont.appendChild(b);
    });
  }
  function textoAvance(s) {
    if (s.recepcionada) {
      var r = s.recogidas + (s.recogidas === 1 ? ' guía recogida' : ' guías recogidas');
      return s.sin_escanear ? r + ' · ' + s.sin_escanear + ' sin escanear' : r;
    }
    var t = s.recogidas ? s.recogidas + (s.recogidas === 1 ? ' guía escaneada' : ' guías escaneadas') : 'sin escanear';
    if (s.faltan) t += ' · faltan ' + s.faltan;
    return t;
  }
  function cargarSolicitudes() {
    if (!navigator.onLine) { pintarSolicitudes(leerLocal('ol-solicitudes', [])); return; }
    fetch(D.urls.pendientes + '?paso=SOLICITUDES', { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) { guardarLocal('ol-solicitudes', j.items || []); pintarSolicitudes(j.items || []); })
      .catch(function () { pintarSolicitudes(leerLocal('ol-solicitudes', [])); });
  }
  function elegirSolicitud(s) {
    estado.paso = 'RECOJO'; estado.sol = s; estado.dest = null; estado.fin = false;
    $('titulo-paso').textContent = s.cliente;
    $('cabecera').textContent = 'Recojo ' + s.numero;
    var destinos = s.destinos || [];
    if (destinos.length > 1) { pintarDestinos(); ir('p-destinos'); return; }
    elegirDestino(destinos[0] || null);
  }
  // v1.117.31: el operador recoge destino por destino; al escanear se valida que la guía vaya a ese destino.
  // v1.117.32: los destinos salen del pedido (producto y bultos); las guías entran al escanearlas
  function textoDestino(d) {
    var t = d.recogidas ? d.recogidas + (d.recogidas === 1 ? ' guía escaneada' : ' guías escaneadas') : 'sin escanear';
    if (d.faltan) t += ' · faltan ' + d.guias.slice(0, 4).join(', ') + (d.faltan > 4 ? '…' : '');
    return t;
  }
  function pintarDestinos() {
    var cont = $('destinos'); cont.innerHTML = '';
    $('destinos-sol').textContent = estado.sol.numero + ' · ' + estado.sol.cliente;
    (estado.sol.destinos || []).forEach(function (d) {
      var b = document.createElement('button');
      b.className = 'item'; b.type = 'button';
      var t = document.createElement('b'); t.className = 'sol'; t.textContent = d.nombre; b.appendChild(t);
      (d.entregas || []).slice(0, 2).forEach(function (e) {
        var l = document.createElement('small'); l.textContent = e; b.appendChild(l);
      });
      var pedido = [(d.productos || []).join(', '), d.bultos ? d.bultos + ' bulto(s)' : ''].filter(Boolean).join(' · ');
      if (pedido) { var p = document.createElement('small'); p.textContent = pedido; b.appendChild(p); }
      var a = document.createElement('small');
      a.className = 'avance' + (d.recogidas ? '' : ' cero');
      a.textContent = textoDestino(d);
      b.appendChild(a);
      b.addEventListener('click', function () { elegirDestino(d); });
      cont.appendChild(b);
    });
  }
  function elegirDestino(d) {
    estado.dest = d;
    pintarTerminar(estado.sol);
    cargarLista('RECOJO');
    ir('p-escanear');
  }
  document.querySelectorAll('.cambiar-destino').forEach(function (b) {
    b.addEventListener('click', function () { detenerCamara(); pintarDestinos(); ir('p-destinos'); });
  });

  // ---------------------------------------------------------------- sonido y vibración
  var audio = null;
  function tono(frecuencias, duracion) {
    try {
      audio = audio || new (window.AudioContext || window.webkitAudioContext)();
      var t = audio.currentTime;
      frecuencias.forEach(function (f, i) {
        var o = audio.createOscillator(), g = audio.createGain();
        o.frequency.value = f; o.type = 'square'; g.gain.value = 0.15;
        o.connect(g); g.connect(audio.destination);
        o.start(t + i * (duracion + 0.05)); o.stop(t + i * (duracion + 0.05) + duracion);
      });
    } catch (e) { /* sin audio */ }
  }
  function bien() { tono([880, 1320], 0.12); if (navigator.vibrate) navigator.vibrate(120); }
  function mal() { tono([220, 180], 0.3); if (navigator.vibrate) navigator.vibrate([300, 120, 300]); }

  function mostrar(clase, icono, titulo, detalle) {
    var r = $('resultado');
    r.className = 'resultado ' + clase;
    r.innerHTML = '<div class="icono"></div><div class="titulo"></div><div class="detalle"></div>';
    r.querySelector('.icono').textContent = icono;
    r.querySelector('.titulo').textContent = titulo;
    r.querySelector('.detalle').textContent = detalle || '';
  }

  // ---------------------------------------------------------------- GPS
  if (navigator.geolocation) {
    navigator.geolocation.watchPosition(function (pos) {
      estado.gps = { lat: pos.coords.latitude.toFixed(6), lng: pos.coords.longitude.toFixed(6) };
    }, function () {}, { enableHighAccuracy: true, maximumAge: 60000, timeout: 20000 });
  }

  // ---------------------------------------------------------------- red
  function csrf() {
    var m = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : window.CSRF;
  }
  function post(url, datos) {
    return fetch(url, { method: 'POST', body: datos, credentials: 'same-origin', headers: { 'X-CSRFToken': csrf() } })
      .then(function (r) {
        var tipo = r.headers.get('Content-Type') || '';
        if (r.status === 403) throw new Error('permiso');
        if (r.redirected || tipo.indexOf('application/json') < 0) throw new Error('sesion');
        return r.json();
      });
  }

  // ---------------------------------------------------------------- lista corta (también sirve sin señal)
  function guardarLocal(clave, valor) { try { localStorage.setItem(clave, JSON.stringify(valor)); } catch (e) {} }
  function leerLocal(clave, defecto) {
    try { return JSON.parse(localStorage.getItem(clave) || 'null') || defecto; } catch (e) { return defecto; }
  }
  function claveLista(paso) {
    return 'ol-lista-' + paso + (paso === 'RECOJO' && estado.sol ? '-' + estado.sol.solicitud +
      (estado.dest ? '-' + estado.dest.clave : '') : '');
  }
  function cargarLista(paso) {
    if (!navigator.onLine) return;
    var sol = paso === 'RECOJO' && estado.sol ? estado.sol.solicitud : '';
    var dest = sol && estado.dest ? '&grupo_destino=' + encodeURIComponent(estado.dest.clave) : '';
    fetch(D.urls.pendientes + '?paso=' + encodeURIComponent(paso) + (sol ? '&solicitud=' + sol : '') + dest,
      { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        guardarLocal(claveLista(paso), j.items || []);
        if (paso === 'RECOJO' && estado.paso === 'RECOJO' && !estado.fin && 'recojo' in j) pintarTerminar(j.recojo);
      })
      .catch(function () {});
  }

  // ---------------------------------------------------------------- v1.117.27: recojo de la solicitud elegida
  // Tras cada guía: «Escanear la siguiente» o «Finalizar» (cierra la solicitud; las guías que faltan, sin escanear)
  var recojo = null;
  function pintarTerminar(r) {
    if (r && estado.sol && r.solicitud === estado.sol.solicitud) {
      ['total', 'recogidas', 'faltan', 'guias', 'destinos'].forEach(function (k) { if (k in r) estado.sol[k] = r[k]; });
      r = estado.sol;
      if (estado.dest && r.destinos) {  // el destino elegido, con su avance al día
        estado.dest = r.destinos.filter(function (d) { return d.clave === estado.dest.clave; })[0] || estado.dest;
      }
    }
    recojo = r && estado.paso === 'RECOJO' ? r : null;
    var hay = !!(recojo && recojo.recogidas > 0);
    document.querySelectorAll('.terminar-recojo').forEach(function (b) {
      b.classList.toggle('oculto', !hay);
      if (hay) b.textContent = 'Finalizar recojo de ' + recojo.numero;
    });
    document.querySelectorAll('.terminar-nota').forEach(function (p) { p.classList.toggle('oculto', !hay); });
    var nota = $('sol-elegida');
    nota.classList.toggle('oculto', !recojo);
    if (recojo) nota.textContent = recojo.numero + ' · ' + textoAvance(recojo);
    var d = recojo ? estado.dest : null;
    $('dest-elegido').classList.toggle('oculto', !d);
    if (d) $('dest-elegido').textContent = 'Destino: ' + d.nombre + ' · ' + textoDestino(d);
    var n = escaneadas().length;
    $('ver-escaneadas').classList.toggle('oculto', !recojo || !n);
    $('ver-escaneadas').textContent = 'Guías escaneadas (' + n + ')';
    $('ir-manual').classList.toggle('oculto', estado.paso !== 'RECOJO' || !estado.sol || estado.fin);
    $('ir-sin-guia').classList.toggle('oculto', estado.paso !== 'RECOJO' || !estado.sol || estado.fin);
    var varios = !!(recojo && recojo.destinos && recojo.destinos.length > 1);
    document.querySelectorAll('.cambiar-destino').forEach(function (b) { b.classList.toggle('oculto', !varios); });
    $('a-solicitudes').classList.toggle('oculto', estado.paso !== 'RECOJO' || estado.fin);
  }
  // v1.117.28: la confirmación es una pantalla de la app (window.confirm no se muestra en los navegadores dentro de
  // otras apps, como WhatsApp, y «Finalizar» no hacía nada)
  document.querySelectorAll('.terminar-recojo').forEach(function (b) {
    b.addEventListener('click', function () {
      if (!recojo) return;
      detenerCamara();
      var r = $('fin-texto');
      r.className = 'resultado ' + (recojo.faltan ? 'amb' : 'ok');
      r.innerHTML = '<div class="titulo"></div><div class="detalle"></div>';
      r.querySelector('.titulo').textContent = recojo.numero + ' · ' + recojo.cliente;
      var t = recojo.recogidas + (recojo.recogidas === 1 ? ' guía escaneada.' : ' guías escaneadas.');
      if (recojo.faltan) {
        t += ' Faltan ' + recojo.faltan + ': ' + recojo.guias.join(', ') + (recojo.faltan > recojo.guias.length ? '…' : '') +
          '. Quedarán como «sin escanear».';
      }
      r.querySelector('.detalle').textContent = t;
      ir('p-finalizar');
    });
  });
  $('fin-no').addEventListener('click', function () { ir('p-escanear'); });
  $('fin-si').addEventListener('click', function () {
    if (!recojo) { ir('p-inicio'); return; }
    if (!navigator.onLine) { mal(); mostrar('mal', '✗', 'Sin señal', 'Necesita señal para finalizar el recojo.'); prepararResultado(false); return; }
    var cual = recojo.solicitud, boton = $('fin-si');
    boton.disabled = true; boton.textContent = 'Finalizando…';
    var espera = function (p) {  // la cola del teléfono nunca deja colgado «Finalizar»
      return Promise.race([p, new Promise(function (ok) { setTimeout(function () { ok([]); }, 6000); })]);
    };
    espera(sincronizar()).then(function () {
      return espera(pendientesCola()).catch(function () { return []; });
    }).then(function (cola) {
      cola = cola || [];
      if (cola.some(function (x) { return x.paso === 'RECOJO'; })) throw new Error('cola');  // lo guardado sin señal
      var f = new FormData(); f.append('solicitud', cual);
      f.append('latitud', estado.gps ? estado.gps.lat : ''); f.append('longitud', estado.gps ? estado.gps.lng : '');
      return post(D.urls.terminar, f);
    }).then(function (j) {
      if (j.ok) {  // listo: vuelve solo al menú principal con el aviso en verde
        bien(); estado.paso = null; estado.sol = null; estado.dest = null; estado.fin = false; pintarTerminar(null);
        avisoInicio('ok', '✓ Recojo terminado', j.mensaje);
        ir('p-inicio');
      } else { mal(); mostrar('mal', '✗', j.mensaje, ''); prepararResultado(false); }
    }).catch(function (e) {
      mal();
      mostrar('mal', '✗', 'No se pudo finalizar el recojo', e.message === 'cola'
        ? 'Hay guías guardadas en el teléfono que aún no se envían. Espere la señal y vuelva a intentar.'
        : e.message === 'sesion' ? 'Inicie sesión nuevamente.' : 'Revise la señal y vuelva a intentar.');
      prepararResultado(false);
    }).then(function () { boton.disabled = false; boton.textContent = 'Sí, finalizar'; });
  });
  function avisoInicio(clase, titulo, detalle) {
    var a = $('aviso-inicio');
    a.className = 'resultado ' + clase;
    a.innerHTML = '<div class="titulo"></div><div class="detalle"></div>';
    a.querySelector('.titulo').textContent = titulo;
    a.querySelector('.detalle').textContent = detalle || '';
    clearTimeout(avisoInicio.t);
    avisoInicio.t = setTimeout(function () { a.className = 'resultado oculto'; }, 15000);
  }
  // v1.117.32: las guías ya escaneadas (del destino elegido); la escaneada por error se quita con dos toques
  function escaneadas() {
    if (!estado.sol || estado.paso !== 'RECOJO') return [];
    var ds = estado.dest ? [estado.dest] : (estado.sol.destinos || []);
    return ds.reduce(function (a, d) { return a.concat(d.escaneadas || []); }, []);
  }
  function pintarEscaneadas() {
    var cont = $('escaneadas'); cont.innerHTML = '';
    $('escaneadas-dest').textContent = estado.sol.numero + (estado.dest ? ' · ' + estado.dest.nombre : '');
    var lista = escaneadas();
    if (!lista.length) {
      var p = document.createElement('p'); p.textContent = 'Todavía no hay guías escaneadas aquí.'; cont.appendChild(p);
    }
    lista.forEach(function (g) {
      var fila = document.createElement('div'); fila.className = 'fila-guia';
      var t = document.createElement('span'); t.textContent = 'Guía ' + g.numero; fila.appendChild(t);
      if (g.quitar) {
        var b = document.createElement('button'); b.type = 'button'; b.textContent = 'Quitar';
        b.addEventListener('click', function () {
          if (!b.classList.contains('seguro')) { b.classList.add('seguro'); b.textContent = 'Sí, quitar'; return; }
          quitarGuia(g, b);
        });
        fila.appendChild(b);
      } else {
        var s = document.createElement('small'); s.textContent = 'ya salió'; fila.appendChild(s);
      }
      cont.appendChild(fila);
    });
  }
  function avisoQuitar(clase, texto) {
    var r = $('resultado-quitar');
    r.className = 'resultado ' + clase; r.textContent = texto;
  }
  function quitarGuia(g, boton) {
    if (!navigator.onLine) { mal(); avisoQuitar('mal', 'Sin señal: necesita señal para quitar la guía.'); return; }
    boton.disabled = true; boton.textContent = 'Quitando…';
    var f = new FormData(); f.append('solicitud', estado.sol.solicitud); f.append('id', g.id);
    post(D.urls.quitar, f).then(function (j) {
      if (j.ok) { bien(); avisoQuitar('ok', '✓ ' + j.mensaje); } else { mal(); avisoQuitar('mal', j.mensaje); }
      if (j.recojo) pintarTerminar(j.recojo);
      pintarEscaneadas(); cargarLista('RECOJO');
    }).catch(function () {
      mal(); avisoQuitar('mal', 'No se pudo quitar: revise la señal y vuelva a intentar.');
      boton.disabled = false; boton.textContent = 'Sí, quitar';
    });
  }
  $('ver-escaneadas').addEventListener('click', function () {
    detenerCamara();
    $('resultado-quitar').className = 'resultado oculto';
    pintarEscaneadas();
    ir('p-escaneadas');
  });
  $('ver-lista').addEventListener('click', function () {
    detenerCamara();
    var items = leerLocal(claveLista(estado.paso), []);
    var cont = $('lista'); cont.innerHTML = '';
    if (!items.length) {
      var p = document.createElement('p');
      p.textContent = estado.paso === 'RECOJO' ? 'No hay guías cargadas por elegir: escanee el código de la guía (entra a la solicitud al escanearla).'
        : 'No hay pendientes en la lista.';
      cont.appendChild(p);
    }
    items.forEach(function (it) {
      var b = document.createElement('button');
      b.className = 'item'; b.type = 'button';
      b.textContent = it.titulo;
      var s = document.createElement('small'); s.textContent = it.detalle; b.appendChild(s);
      b.addEventListener('click', function () { leido('', it.id, it); });
      cont.appendChild(b);
    });
    ir('p-lista');
  });

  // ---------------------------------------------------------------- v1.117.33: la guía que no se puede escanear
  // se llena a mano con lo que dice la guía impresa; entra a la solicitud en el destino elegido, ya recogida
  function llegadasManual() {
    var ds = estado.dest ? [estado.dest] : (estado.sol.destinos || []);
    return ds.reduce(function (a, d) { return a.concat(d.llegadas || []); }, []);
  }
  function pintarLlegadasManual() {
    var cont = $('m-llegadas'); cont.innerHTML = '';
    var lista = llegadasManual();
    $('m-otra').classList.toggle('oculto', lista.length > 0);
    if (!lista.length) return;
    var l = document.createElement('label'); l.htmlFor = 'm-llegada'; l.textContent = 'Punto de llegada';
    var sel = document.createElement('select'); sel.id = 'm-llegada'; sel.className = 'campo';
    lista.forEach(function (x, i) {
      var o = document.createElement('option'); o.value = String(i); o.textContent = x.direccion; sel.appendChild(o);
    });
    var otra = document.createElement('option'); otra.value = 'otra'; otra.textContent = 'Otra dirección…'; sel.appendChild(otra);
    sel.addEventListener('change', function () { $('m-otra').classList.toggle('oculto', sel.value !== 'otra'); });
    cont.appendChild(l); cont.appendChild(sel);
  }
  function avisoManual(clase, texto) {
    var r = $('resultado-manual');
    r.className = 'resultado ' + clase; r.textContent = texto;
    window.scrollTo(0, 0);
  }
  // v1.117.45: el cliente no tiene guía: la misma pantalla, sin serie ni número y con «qué se recoge»
  var sinGuia = false;
  function abrirManual(sg) {
    sinGuia = sg;
    $('manual-titulo').textContent = sg ? 'Recoger sin guía' : 'Llenar la guía a mano';
    $('m-nota-sg').classList.toggle('oculto', !sg);
    $('m-que').classList.toggle('oculto', !sg);
    $('m-numeracion').classList.toggle('oculto', sg);
    $('m-mas').classList.toggle('oculto', sg);
    $('m-guardar').textContent = sg ? 'Guardar la carga' : 'Guardar la guía';
  }
  $('ir-sin-guia').addEventListener('click', function () {
    $('ir-manual').click();
    abrirManual(true);
    setTimeout(function () { try { $('m-contenido').focus(); } catch (e) {} }, 320);
  });
  $('ir-manual').addEventListener('click', function () {
    abrirManual(false);
    detenerCamara();
    $('form-manual').reset();
    $('form-manual').querySelectorAll('.campo').forEach(function (c) { c.classList.remove('error'); });
    $('resultado-manual').className = 'resultado oculto';
    var d = estado.dest;
    $('manual-dest').classList.toggle('oculto', !d);
    if (d) $('manual-dest').textContent = estado.sol.numero + ' · Destino: ' + d.nombre;
    pintarLlegadasManual();
    ir('p-manual');
    setTimeout(function () { try { $('m-serie').focus(); } catch (e) {} }, 300);
  });
  function datosManual() {
    var v = function (id) { return $(id).value.trim(); };
    var m = { serie: v('m-serie').toUpperCase(), numero: v('m-numero').replace(/\D/g, ''), bultos: v('m-bultos'),
      peso: v('m-peso').replace(',', '.'), ruc: v('m-ruc').replace(/\D/g, ''), destinatario_doc: v('m-dest-doc').replace(/\D/g, ''),
      destinatario: v('m-dest-nombre'), fecha: v('m-fecha'), direccion: '', ubigeo: '' };
    if (sinGuia) { m = { sin_guia: 1, contenido: v('m-contenido'), bultos: m.bultos, peso: m.peso, direccion: '', ubigeo: '' }; }
    var sel = $('m-llegada'), lista = llegadasManual();
    if (sel && sel.value !== 'otra') { m.direccion = lista[+sel.value].direccion; m.ubigeo = lista[+sel.value].ubigeo; }
    else { m.direccion = v('m-direccion'); m.ubigeo = v('m-ubigeo').replace(/\D/g, ''); }
    var malos = [];
    if (sinGuia) { if (m.contenido.length < 3) malos.push('m-contenido'); }
    else {
      if (!/^[A-Z0-9]{4}$/.test(m.serie)) malos.push('m-serie');
      if (!m.numero) malos.push('m-numero');
      if (m.ruc && m.ruc.length !== 11) malos.push('m-ruc');
    }
    if (!(+m.bultos > 0)) malos.push('m-bultos');
    if (!(+m.peso > 0)) malos.push('m-peso');
    if (!sel || sel.value === 'otra') {
      if (!m.direccion) malos.push('m-direccion');
      if (m.ubigeo.length !== 6) malos.push('m-ubigeo');
    }
    $('form-manual').querySelectorAll('.campo').forEach(function (c) { c.classList.toggle('error', malos.indexOf(c.id) >= 0); });
    return malos.length ? null : m;
  }
  $('form-manual').addEventListener('submit', function (ev) {
    ev.preventDefault();
    var m = datosManual();
    if (!m) { mal(); avisoManual('mal', sinGuia ? 'Revise lo marcado en rojo: qué se recoge, bultos, peso y punto de llegada.' : 'Revise lo marcado en rojo: serie (4 letras o números), número, bultos, peso y punto de llegada.'); return; }
    var registro = {
      id_local: String(Date.now()) + Math.random().toString(16).slice(2, 8), paso: 'RECOJO', qr: '', id: '',
      latitud: estado.gps ? estado.gps.lat : '', longitud: estado.gps ? estado.gps.lng : '',
      cuando: new Date().toISOString(), foto: null, titulo: m.sin_guia ? 'Carga sin guía (' + m.bultos + ' bulto(s))' : 'Guía ' + m.serie + '-' + m.numero + ' (a mano)',
      solicitud: String(estado.sol.solicitud), grupo_destino: estado.dest ? estado.dest.clave : '',
      manual: JSON.stringify(m)
    };
    var boton = $('m-guardar'); boton.disabled = true; boton.textContent = 'Guardando…';
    var listo = function () { boton.disabled = false; boton.textContent = sinGuia ? 'Guardar la carga' : 'Guardar la guía'; };
    enviar(registro).then(function (j) {
      listo();
      if ('recojo' in j) pintarTerminar(j.recojo);
      if (!j.ok) { mal(); avisoManual('mal', j.mensaje); return; }
      bien(); mostrar('ok', '✓', 'Listo', j.mensaje);
      $('confirmar').classList.add('oculto'); $('otra-vez').classList.remove('oculto'); despues(true); ir('p-resultado');
    }).catch(function (e) {
      if (e.message === 'sesion') { listo(); mal(); avisoManual('mal', 'Inicie sesión nuevamente.'); return; }
      encolar(registro).then(function () {
        listo(); bien();
        mostrar('amb', '✓', 'Guardado en el teléfono', registro.titulo + ': se enviará solo cuando vuelva la señal.');
        estado.sol.recogidas = (estado.sol.recogidas || 0) + 1;
        if (estado.dest) estado.dest.recogidas = (estado.dest.recogidas || 0) + 1;
        $('confirmar').classList.add('oculto'); $('otra-vez').classList.remove('oculto'); despues(true); pintarRed(); ir('p-resultado');
      });
    });
  });

  // ---------------------------------------------------------------- cámara y QR
  var flujo = null, buscando = false, detector = null;
  if ('BarcodeDetector' in window) {
    try { detector = new window.BarcodeDetector({ formats: ['qr_code'] }); } catch (e) { detector = null; }
  }
  function detenerCamara() {
    buscando = false;
    if (flujo) { flujo.getTracks().forEach(function (t) { t.stop(); }); flujo = null; }
    $('video').classList.add('oculto'); $('detener').classList.add('oculto'); $('escanear').classList.remove('oculto');
  }
  $('detener').addEventListener('click', detenerCamara);
  $('escanear').addEventListener('click', function () {
    try { audio = audio || new (window.AudioContext || window.webkitAudioContext)(); } catch (e) {}
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) { $('foto-qr').click(); return; }
    navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' }, audio: false }).then(function (s) {
      flujo = s; var v = $('video'); v.srcObject = s; v.classList.remove('oculto');
      $('detener').classList.remove('oculto'); $('escanear').classList.add('oculto');
      v.play(); buscando = true; buscar();
    }).catch(function () { $('foto-qr').click(); });  // sin permiso o sin HTTPS: foto del código
  });
  var lienzo = document.createElement('canvas');
  function decodificar(fuente, ancho, alto) {
    if (detector) {
      return detector.detect(fuente).then(function (r) { return r.length ? r[0].rawValue : decodificarJs(fuente, ancho, alto); })
        .catch(function () { return decodificarJs(fuente, ancho, alto); });
    }
    return Promise.resolve(decodificarJs(fuente, ancho, alto));
  }
  function decodificarJs(fuente, ancho, alto) {
    if (!window.jsQR || !ancho) return null;
    var esc = Math.min(1, 1000 / Math.max(ancho, alto));
    lienzo.width = Math.round(ancho * esc); lienzo.height = Math.round(alto * esc);
    var ctx = lienzo.getContext('2d'); ctx.drawImage(fuente, 0, 0, lienzo.width, lienzo.height);
    var d = ctx.getImageData(0, 0, lienzo.width, lienzo.height), r = window.jsQR(d.data, d.width, d.height);
    return r ? r.data : null;
  }
  function buscar() {
    if (!buscando) return;
    var v = $('video');
    if (v.readyState < 2) { setTimeout(buscar, 200); return; }
    decodificar(v, v.videoWidth, v.videoHeight).then(function (texto) {
      if (texto) { detenerCamara(); leido(texto, null, null); } else setTimeout(buscar, 250);
    });
  }
  $('foto-qr').addEventListener('change', function () {
    var f = this.files[0]; this.value = '';
    if (!f) return;
    var img = new Image(), url = URL.createObjectURL(f);
    img.onload = function () {
      decodificar(img, img.naturalWidth, img.naturalHeight).then(function (texto) {
        URL.revokeObjectURL(url);
        if (texto) leido(texto, null, null);
        else { mal(); mostrar('mal', '✗', 'No se pudo leer el código', 'Acérquese más o elija la guía de la lista.'); prepararResultado(false); }
      });
    };
    img.src = url;
  });

  // ---------------------------------------------------------------- después de leer: verde o rojo
  function prepararResultado(ok) {
    var pide = ok && estado.info || {};
    $('pide-foto').classList.toggle('oculto', !pide.foto);
    $('pide-dni').classList.toggle('oculto', !pide.dni);
    $('pide-numero').classList.toggle('oculto', !pide.numero);  // v1.117.25: guía de envío de la agencia
    $('numero').value = '';
    $('pide-bultos').classList.toggle('oculto', !pide.bultos || !!pide.carga);  // v1.117.35: el operador digita los bultos
    $('bultos').value = pide.bultos && pide.bultos_guia ? String(pide.bultos_guia) : '';
    $('pide-bultos').classList.remove('error');
    pintarCarga(pide);  // v1.117.59: tipos de carga, peso y punto de llegada de la guía transportista
    $('confirmar').classList.toggle('oculto', !ok);
    $('otra-vez').classList.remove('oculto');
    $('tomar-foto').textContent = pide.foto || 'Tomar foto';
    estado.foto = null; $('vista-foto').style.display = 'none'; $('dni').value = ''; limpiarFirma();
    estado.fotos = []; pintarFotos();
    pintarLlegada(ok && estado.paso === 'LLEGADA' ? D.al_llegar : ok && estado.paso === 'ENTREGA' ? D.al_entregar : null);
    ir('p-resultado');
    if (pide.foto && !pide.fotos) setTimeout(function () { try { $('foto').click(); } catch (e) {} }, 400);  // se abre sola
    else if (pide.bultos && !pide.carga && !$('bultos').value) setTimeout(function () { try { $('bultos').focus(); } catch (e) {} }, 300);
  }

  // ---------------------------------------------------------------- v1.117.59: carga, peso y llegada de la GRT
  function tiposCarga() { return (estado.info && estado.info.tipos) || D.tipos_carga || []; }
  function filaCarga(tipo, cantidad) {
    var fila = document.createElement('div'); fila.className = 'fila-carga';
    var sel = document.createElement('select'); sel.className = 'campo'; sel.setAttribute('aria-label', 'Tipo de carga');
    tiposCarga().forEach(function (t) {
      var o = document.createElement('option'); o.value = t.clave; o.textContent = t.nombre;
      if (t.clave === tipo) o.selected = true;
      sel.appendChild(o);
    });
    var num = document.createElement('input'); num.className = 'campo'; num.type = 'number'; num.min = '1'; num.step = '1';
    num.setAttribute('inputmode', 'numeric'); num.setAttribute('aria-label', 'Cantidad'); num.placeholder = 'Cant.';
    num.value = cantidad || '';
    var quitar = document.createElement('button'); quitar.type = 'button'; quitar.textContent = '✕';
    quitar.setAttribute('aria-label', 'Quitar este tipo de carga');
    quitar.addEventListener('click', function () {
      if ($('cargas').children.length > 1) fila.remove(); else { num.value = ''; num.focus(); }
    });
    fila.appendChild(sel); fila.appendChild(num); fila.appendChild(quitar);
    $('cargas').appendChild(fila);
    return num;
  }
  $('otra-carga').addEventListener('click', function () {
    var usados = Array.prototype.map.call($('cargas').querySelectorAll('select'), function (x) { return x.value; });
    var libre = tiposCarga().filter(function (t) { return usados.indexOf(t.clave) < 0; })[0];
    filaCarga(libre ? libre.clave : '', '').focus();
  });
  function pintarCarga(pide) {
    var hay = !!pide.carga;
    $('pide-carga').classList.toggle('oculto', !hay); $('pide-carga').classList.remove('error');
    $('cargas').innerHTML = '';
    if (!hay) return;
    filaCarga('', pide.bultos_guia ? String(pide.bultos_guia) : '');
    $('peso').value = pide.peso_guia || ''; $('peso').classList.remove('error');
    var l = pide.llegada;
    $('llegada-grt').classList.toggle('oculto', !l); $('llegada-grt').classList.remove('error');
    $('llegada-ok').checked = false; $('llegada-editar').open = false;
    $('llegada-dir').value = ''; $('llegada-ubigeo').value = '';
    $('llegada-dir').classList.remove('error'); $('llegada-ubigeo').classList.remove('error');
    if (l) {
      $('llegada-texto').textContent = l.direccion ? l.direccion + (l.lugar ? ' · ' + l.lugar : '') : 'La guía no trae el punto de llegada: escríbalo abajo.';
      $('llegada-dir').value = l.direccion || ''; $('llegada-ubigeo').value = l.ubigeo || '';
      if (!l.direccion || !l.ubigeo) $('llegada-editar').open = true;
    }
  }
  function datosCarga() {  // null si falta algo (lo marca en rojo)
    var filas = [], completas = true;
    $('cargas').querySelectorAll('.fila-carga').forEach(function (f) {
      var tipo = f.querySelector('select').value, n = f.querySelector('input'), v = n.value.trim();
      var ok = /^\d+$/.test(v) && +v >= 1;
      n.classList.toggle('error', !ok);
      if (!ok) completas = false; else filas.push({ tipo: tipo, cantidad: +v });
    });
    var peso = $('peso').value.trim().replace(',', '.');
    var pesoOk = /^\d+(\.\d+)?$/.test(peso) && +peso > 0;
    $('peso').classList.toggle('error', !pesoOk);
    var l = estado.info && estado.info.llegada, conLlegada = !!l && !$('llegada-grt').classList.contains('oculto');
    var dir = $('llegada-dir').value.trim(), ubi = $('llegada-ubigeo').value.trim();
    var editada = conLlegada && (dir !== (l.direccion || '') || ubi !== (l.ubigeo || ''));
    var ubiOk = !conLlegada || !ubi || /^\d{6}$/.test(ubi);
    $('llegada-ubigeo').classList.toggle('error', !ubiOk);
    if (!ubiOk) $('llegada-editar').open = true;
    if (!completas || !filas.length || !pesoOk || !ubiOk) { $('pide-carga').classList.add('error'); return null; }
    $('pide-carga').classList.remove('error');
    return { cargas: JSON.stringify(filas), peso: peso, bultos: String(filas.reduce(function (a, f) { return a + f.cantidad; }, 0)),
             llegada_ok: conLlegada ? ($('llegada-ok').checked ? '1' : '0') : '',
             llegada_direccion: editada ? dir : '', llegada_ubigeo: editada ? ubi : '' };
  }

  // v1.117.23: al recibir el despacho en destino, ¿sale a reparto o queda en custodia en la casa del operador?
  // v1.117.59: también al entregar: entregado con las 4 fotos de las guías o en custodia para otra coordinación
  function pintarLlegada(opciones) {
    var cont = $('al-llegar'); cont.innerHTML = ''; estado.destino = '';
    cont.classList.toggle('oculto', !opciones);
    if (!opciones) return;
    Object.keys(opciones).forEach(function (clave, i) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'grande sec'; b.textContent = opciones[clave];
      b.addEventListener('click', function () {
        estado.destino = clave;
        cont.querySelectorAll('button').forEach(function (x) { x.classList.toggle('elegido', x === b); });
        if (estado.paso === 'ENTREGA') $('pide-foto').classList.toggle('oculto', clave === 'CUSTODIA');
      });
      cont.appendChild(b);
      if (i === 0) b.click();  // por defecto: sale a reparto
    });
  }

  function coincideLocal(qr, item) {
    if (!item) return null;
    var lista = leerLocal(claveLista(estado.paso), []);
    return lista.filter(function (it) {
      return (item && it.id === item.id) || (qr && (it.qr === qr || (it.serie && it.numero &&
        qr.toUpperCase().indexOf(it.serie + '-') >= 0 && qr.indexOf(it.numero) >= 0)));
    })[0] || null;
  }

  function leido(qr, id, item) {
    estado.qr = qr || ''; estado.id = id; estado.info = null;
    var f = new FormData(); f.append('paso', estado.paso); f.append('qr', estado.qr); if (id) f.append('id', id);
    if (estado.paso === 'RECOJO' && estado.sol) f.append('solicitud', estado.sol.solicitud);
    if (estado.paso === 'RECOJO' && estado.sol && estado.dest) f.append('grupo_destino', estado.dest.clave);
    if (!navigator.onLine) return sinSenal(qr, item);
    if (!estado.sol && /^https:\/\/[^/]*sunat\.gob\.pe\//i.test(estado.qr)) {  // v1.117.30: SUNAT puede tardar en responder
      mostrar('amb', '…', 'Leyendo la guía en SUNAT…', 'Espere: puede tardar hasta un minuto.');
      $('confirmar').classList.add('oculto'); $('otra-vez').classList.add('oculto');
      document.querySelectorAll('.terminar-recojo, .terminar-nota').forEach(function (x) { x.classList.add('oculto'); });
      ir('p-resultado');
    }
    post(D.urls.verificar, f).then(function (j) {
      if (j.ok) {
        estado.info = j; bien(); mostrar('ok', '✓', j.titulo, j.detalle); prepararResultado(true);
      } else {
        mal(); mostrar(j.repetida ? 'amb' : 'mal', j.repetida ? '!' : '✗', j.mensaje, ''); prepararResultado(false);
        if ('recojo' in j) pintarTerminar(j.recojo);
      }
    }).catch(function (e) {
      if (e.message === 'sesion') { mal(); mostrar('mal', '✗', 'Inicie sesión nuevamente', ''); prepararResultado(false); }
      else sinSenal(qr, item);
    });
  }

  function sinSenal(qr, item) {
    var conocido = item || coincideLocal(qr, { id: null });
    var pasoFoto = D.pide_foto[estado.paso] || '';
    estado.info = { foto: pasoFoto, dni: false, numero: estado.paso === 'EMBARQUE',
                    fotos: estado.paso === 'ENTREGA' ? (D.fotos_entrega || 4) : 0,
                    bultos: estado.paso === 'RECOJO', carga: estado.paso === 'RECOJO', tipos: D.tipos_carga, llegada: null };
    if (conocido) { bien(); mostrar('ok', '✓', conocido.titulo, conocido.detalle + ' · sin señal: se enviará después'); }
    else { tono([660], 0.15); mostrar('amb', '?', 'Sin señal', 'Se guardará en el teléfono y se revisará al volver la conexión.'); }
    prepararResultado(true);
  }

  $('otra-vez').addEventListener('click', function () {
    if (estado.fin) { estado.fin = false; ir('p-inicio'); return; }  // ya finalizó: a sus solicitudes
    ir('p-escanear');
  });

  // ---------------------------------------------------------------- foto (reducida a menos de 1 MB)
  $('tomar-foto').addEventListener('click', function () { $('foto').click(); });
  // v1.117.59: la entrega pide varias fotos (las 4 de las guías); se ven en miniatura y se puede quitar una
  function cuantasFotos() { return (estado.info && estado.info.fotos) || 0; }
  function pintarFotos() {
    var n = cuantasFotos(), cont = $('fotos-tomadas'); cont.innerHTML = '';
    cont.classList.toggle('oculto', !n);
    $('tomar-foto').disabled = false;
    if (!n) return;
    for (var k = 0; k < n; k++) {
      var celda = document.createElement('div'), blob = estado.fotos[k];
      if (blob) {
        var img = document.createElement('img'); img.src = URL.createObjectURL(blob); img.alt = 'Foto ' + (k + 1);
        var x = document.createElement('button'); x.type = 'button'; x.textContent = '×'; x.setAttribute('aria-label', 'Quitar la foto ' + (k + 1));
        x.addEventListener('click', (function (i) { return function () { estado.fotos.splice(i, 1); pintarFotos(); }; })(k));
        celda.appendChild(img); celda.appendChild(x);
      } else celda.textContent = String(k + 1);
      cont.appendChild(celda);
    }
    $('tomar-foto').textContent = estado.fotos.length >= n ? 'Las ' + n + ' fotos están listas'
      : 'Tomar foto ' + (estado.fotos.length + 1) + ' de ' + n;
    $('tomar-foto').disabled = estado.fotos.length >= n;
  }
  $('foto').addEventListener('change', function () {
    var f = this.files[0]; this.value = '';
    if (!f) return;
    reducir(f).then(function (blob) {
      if (cuantasFotos()) {
        if (estado.fotos.length < cuantasFotos()) estado.fotos.push(blob);
        pintarFotos(); bien(); return;
      }
      estado.foto = blob;
      var v = $('vista-foto'); v.src = URL.createObjectURL(blob); v.style.display = 'block';
      $('tomar-foto').textContent = 'Tomar otra foto';
      bien();
    });
  });
  function reducir(archivo) {
    return new Promise(function (ok) {
      var img = new Image(), url = URL.createObjectURL(archivo);
      img.onload = function () {
        var esc = Math.min(1, MAX_LADO / Math.max(img.naturalWidth, img.naturalHeight));
        var c = document.createElement('canvas');
        c.width = Math.round(img.naturalWidth * esc); c.height = Math.round(img.naturalHeight * esc);
        c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
        URL.revokeObjectURL(url);
        c.toBlob(function (b) { ok(b || archivo); }, 'image/jpeg', 0.8);
      };
      img.onerror = function () { ok(archivo); };
      img.src = url;
    });
  }

  // ---------------------------------------------------------------- firma en pantalla
  var firma = $('firma'), fctx = firma.getContext('2d'), trazando = false, firmado = false;
  function ajustarFirma() {
    var r = firma.getBoundingClientRect();
    if (!r.width) return;
    firma.width = Math.round(r.width); firma.height = Math.round(r.height);
    fctx.lineWidth = 3; fctx.lineCap = 'round'; fctx.strokeStyle = '#000';
  }
  function punto(e) { var r = firma.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; }
  firma.addEventListener('pointerdown', function (e) {
    if (firma.width !== Math.round(firma.getBoundingClientRect().width)) ajustarFirma();
    trazando = true; firmado = true; var p = punto(e); fctx.beginPath(); fctx.moveTo(p[0], p[1]);
    firma.setPointerCapture(e.pointerId);
  });
  firma.addEventListener('pointermove', function (e) {
    if (!trazando) return; var p = punto(e); fctx.lineTo(p[0], p[1]); fctx.stroke();
  });
  firma.addEventListener('pointerup', function () { trazando = false; });
  function limpiarFirma() { ajustarFirma(); fctx.clearRect(0, 0, firma.width, firma.height); firmado = false; }
  $('borrar-firma').addEventListener('click', limpiarFirma);

  // ---------------------------------------------------------------- confirmar (con señal o en cola)
  $('confirmar').addEventListener('click', function () {
    var info = estado.info || {};
    var custodia = estado.paso === 'ENTREGA' && estado.destino === 'CUSTODIA';
    if (info.fotos && !custodia && estado.fotos.length < info.fotos) { mal(); $('foto').click(); return; }
    if (info.foto && !info.fotos && !estado.foto) { mal(); $('foto').click(); return; }
    var dni = $('dni').value.replace(/\D/g, '');
    if (info.dni && dni.length !== 8) { mal(); $('dni').focus(); return; }
    var bultos = $('bultos').value.trim(), carga = null;
    if (info.carga) {  // v1.117.59: tipos de carga, peso y punto de llegada
      carga = datosCarga();
      if (!carga) { mal(); return; }
      bultos = carga.bultos;
    } else if (info.bultos && !(/^\d+$/.test(bultos) && +bultos >= 1)) {  // v1.117.35: obligatorio en el recojo
      mal(); $('pide-bultos').classList.add('error'); $('bultos').focus(); return;
    }
    $('pide-bultos').classList.remove('error');
    var registro = {
      id_local: String(Date.now()) + Math.random().toString(16).slice(2, 8), paso: estado.paso, qr: estado.qr,
      id: estado.id || '', dni: dni, firma: info.dni && firmado ? firma.toDataURL('image/png') : '',
      latitud: estado.gps ? estado.gps.lat : '', longitud: estado.gps ? estado.gps.lng : '',
      cuando: new Date().toISOString(), foto: info.fotos ? null : estado.foto || null,
      fotos: info.fotos && !custodia ? estado.fotos.slice() : [], titulo: $('resultado').querySelector('.titulo').textContent,
      destino: estado.paso === 'LLEGADA' || estado.paso === 'ENTREGA' ? estado.destino : '',
      numero: info.numero ? $('numero').value.trim() : '',
      bultos: info.bultos ? bultos : '',
      cargas: carga ? carga.cargas : '', peso: carga ? carga.peso : '', llegada_ok: carga ? carga.llegada_ok : '',
      llegada_direccion: carga ? carga.llegada_direccion : '', llegada_ubigeo: carga ? carga.llegada_ubigeo : '',
      solicitud: estado.paso === 'RECOJO' && estado.sol ? String(estado.sol.solicitud) : '',
      grupo_destino: estado.paso === 'RECOJO' && estado.sol && estado.dest ? estado.dest.clave : ''
    };
    $('confirmar').disabled = true;
    enviar(registro).then(function (j) {
      $('confirmar').disabled = false;
      if (j.ok) { bien(); mostrar('ok', '✓', 'Listo', j.mensaje); }
      else { mal(); mostrar('mal', '✗', j.mensaje, ''); }
      despues(j.ok);
      if ('recojo' in j) pintarTerminar(j.recojo);
    }).catch(function () {
      encolar(registro).then(function () {
        $('confirmar').disabled = false; bien();
        mostrar('amb', '✓', 'Guardado en el teléfono', 'Se enviará solo cuando vuelva la señal.');
        if (registro.paso === 'RECOJO' && estado.sol) {  // cuenta en el teléfono hasta que se envíe
          estado.sol.recogidas = (estado.sol.recogidas || 0) + 1;
          if (estado.sol.faltan && registro.id) estado.sol.faltan -= 1;
          if (estado.dest) estado.dest.recogidas = (estado.dest.recogidas || 0) + 1;
        }
        despues(true); pintarRed();
      });
    });
  });
  function despues(ok) {
    $('pide-foto').classList.add('oculto'); $('pide-dni').classList.add('oculto'); $('confirmar').classList.add('oculto');
    $('pide-numero').classList.add('oculto'); $('pide-bultos').classList.add('oculto'); $('pide-carga').classList.add('oculto');
    $('al-llegar').classList.add('oculto');
    $('otra-vez').textContent = estado.fin ? 'Volver a mis solicitudes' : ok ? 'Escanear la siguiente' : 'Volver a escanear';
    if (estado.paso === 'RECOJO' && !estado.fin) pintarTerminar(estado.sol);
    if (!estado.fin) cargarLista(estado.paso);
  }

  function formulario(r) {
    var f = new FormData();
    ['id_local', 'paso', 'qr', 'id', 'dni', 'firma', 'latitud', 'longitud', 'cuando', 'destino', 'numero', 'solicitud', 'grupo_destino', 'manual', 'bultos', 'cargas', 'peso', 'llegada_ok', 'llegada_direccion', 'llegada_ubigeo'].forEach(function (k) { f.append(k, r[k] || ''); });
    if (r.foto) f.append('foto', r.foto, 'foto.jpg');
    (r.fotos || []).forEach(function (b, i) { f.append('fotos', b, 'foto' + (i + 1) + '.jpg'); });  // v1.117.59
    return f;
  }
  function enviar(r) {
    if (!navigator.onLine) return Promise.reject(new Error('sin-senal'));
    return post(D.urls.registrar, formulario(r));
  }

  // ---------------------------------------------------------------- cola sin señal (IndexedDB)
  function base() {
    return new Promise(function (ok, error) {
      var r = indexedDB.open('ceiba-operador', 1);
      r.onupgradeneeded = function () { r.result.createObjectStore('cola', { keyPath: 'id_local' }); };
      r.onsuccess = function () { ok(r.result); }; r.onerror = function () { error(r.error); };
    });
  }
  function tx(modo, fn) {
    return base().then(function (db) {
      return new Promise(function (ok, error) {
        var t = db.transaction('cola', modo), res = fn(t.objectStore('cola'));
        t.oncomplete = function () { ok(res && res.result); }; t.onerror = function () { error(t.error); };
      });
    });
  }
  function encolar(r) { return tx('readwrite', function (s) { return s.put(r); }); }
  function pendientesCola() { return tx('readonly', function (s) { return s.getAll(); }).then(function (x) { return x || []; }); }
  function quitar(id) { return tx('readwrite', function (s) { return s.delete(id); }); }

  var sincronizando = null;
  function sincronizar() {  // devuelve la promesa del envío en curso (para «Finalizar»)
    if (sincronizando) return sincronizando;
    if (!navigator.onLine) return Promise.resolve();
    sincronizando = pendientesCola().then(function (lista) {
      return lista.reduce(function (p, r) {
        return p.then(function () {
          return post(D.urls.registrar, formulario(r)).then(function (j) {
            if (!j.ok) problema(r.titulo + ': ' + j.mensaje);
            return quitar(r.id_local);
          }).catch(function () { /* sigue en la cola */ });
        });
      }, Promise.resolve());
    }).catch(function () {}).then(function () { sincronizando = null; pintarRed(); });
    return sincronizando;
  }
  function problema(texto) {
    var lista = leerLocal('ol-problemas', []); lista.unshift(texto); guardarLocal('ol-problemas', lista.slice(0, 10));
    pintarProblemas();
  }
  function pintarProblemas() {
    var cont = $('problemas'); cont.innerHTML = '';
    leerLocal('ol-problemas', []).forEach(function (t) {
      var d = document.createElement('div'); d.className = 'resultado mal';
      d.innerHTML = '<div class="detalle"></div>'; d.firstChild.textContent = t; cont.appendChild(d);
    });
    if (cont.childNodes.length) {
      var b = document.createElement('button'); b.className = 'enlace'; b.type = 'button'; b.textContent = 'Ya lo revisé';
      b.addEventListener('click', function () { guardarLocal('ol-problemas', []); pintarProblemas(); });
      cont.appendChild(b);
    }
  }
  function pintarRed() {
    pendientesCola().then(function (lista) {
      var red = $('red');
      red.classList.toggle('sin', !navigator.onLine || lista.length > 0);
      red.textContent = (navigator.onLine ? 'En línea' : 'Sin señal') + (lista.length ? ' · ' + lista.length + ' por enviar' : '');
    }).catch(function () {});
  }
  window.addEventListener('online', function () { pintarRed(); sincronizar(); });
  window.addEventListener('offline', pintarRed);
  setInterval(sincronizar, 30000);
  pintarRed(); pintarProblemas(); sincronizar();
  guardarLocal('ol-solicitudes', D.solicitudes || []); pintarSolicitudes(D.solicitudes || []);

  // ---------------------------------------------------------------- v1.117.59: finalizar la ruta y despacho
  function avisoDespacho(clase, titulo, detalle) {
    var a = $('aviso-despacho'); if (!a) return;
    a.className = 'resultado ' + clase; a.querySelector('.titulo').textContent = titulo;
    a.querySelector('.detalle').textContent = detalle || '';
  }
  function pintarDespachos(lista) {
    var cont = $('despachos'); if (!cont) return;
    cont.innerHTML = '';
    if (!lista || !lista.length) return;
    var h = document.createElement('h1'); h.textContent = 'Listo para despacho'; cont.appendChild(h);
    lista.forEach(function (d) {
      var caja = document.createElement('div'); caja.className = 'item';
      var t = document.createElement('b'); t.className = 'sol'; t.textContent = d.destino; caja.appendChild(t);
      var l = document.createElement('small');
      l.textContent = d.numero + ' · ' + d.listas + ' guía(s) · ' + d.bultos + ' bulto(s) · ' + d.agencia +
        (d.esperan ? ' · ' + d.esperan + ' esperan otra ruta' : '');
      caja.appendChild(l);
      if (d.falta) { var f = document.createElement('small'); f.textContent = d.falta; f.style.color = 'var(--mal)'; caja.appendChild(f); }
      var b = document.createElement('button'); b.type = 'button'; b.className = 'grande'; b.style.marginTop = '12px';
      b.textContent = 'Emitir guía remitente'; b.disabled = !!d.falta;
      b.addEventListener('click', function () {
        if (!navigator.onLine) { mal(); avisoDespacho('mal', 'Sin señal', 'La guía remitente se emite con conexión.'); return; }
        b.disabled = true; b.textContent = 'Emitiendo…';
        var f = new FormData(); f.append('grupo', d.id);
        post(D.urls.emitir_grr, f).then(function (j) {
          if (j.ok) { bien(); avisoDespacho('ok', 'Guía remitente emitida', j.mensaje); }
          else { mal(); avisoDespacho('mal', j.mensaje, ''); }
          pintarDespachos(j.despachos);
        }).catch(function () { mal(); avisoDespacho('mal', 'No se pudo emitir', 'Revise la señal e intente otra vez.'); b.disabled = false; b.textContent = 'Emitir guía remitente'; });
      });
      caja.appendChild(b);
      cont.appendChild(caja);
    });
  }
  pintarDespachos(D.despachos || []);
  if ($('finalizar-ruta')) {
    $('finalizar-ruta').addEventListener('click', function () { ir('p-fin-ruta'); });
    $('fin-ruta-si').addEventListener('click', function () {
      var boton = this;
      if (!navigator.onLine) { mal(); ir('p-inicio'); avisoDespacho('mal', 'Sin señal', 'Finalice la ruta cuando vuelva la conexión.'); return; }
      boton.disabled = true; boton.textContent = 'Enviando…';
      sincronizar().then(function () { return pendientesCola(); }).then(function (cola) {
        if (cola.length) throw new Error('cola');  // primero se envía lo guardado sin señal
        return post(D.urls.despacho, new FormData());
      }).then(function (j) {
        if (j.ok) { bien(); avisoDespacho('ok', 'Ruta enviada a despacho', j.mensaje); cargarSolicitudes(); }
        else { mal(); avisoDespacho('mal', j.mensaje, ''); }
        pintarDespachos(j.despachos);
      }).catch(function (e) {
        mal(); avisoDespacho('mal', e.message === 'cola' ? 'Faltan enviar recojos guardados sin señal' : 'No se pudo enviar',
          'Espere a tener señal e intente otra vez.');
      }).then(function () { boton.disabled = false; boton.textContent = 'Sí, finalizar y enviar a despacho'; ir('p-inicio'); });
    });
  }

  // ---------------------------------------------------------------- v1.117.16: punto de partida de la ruta (su casa)
  var botonSalida = $('mi-salida');
  if (botonSalida) {
    botonSalida.addEventListener('click', function () {
      var msg = $('mi-salida-msg');
      if (!navigator.geolocation) { msg.textContent = 'Este celular no da la ubicación.'; return; }
      msg.textContent = 'Buscando su ubicación…';
      navigator.geolocation.getCurrentPosition(function (pos) {
        var f = new FormData();
        f.append('latitud', pos.coords.latitude.toFixed(6));
        f.append('longitud', pos.coords.longitude.toFixed(6));
        post(D.urls.salida, f).then(function (r) { msg.textContent = r.mensaje; })
          .catch(function () { msg.textContent = 'No se pudo guardar: revise la señal e intente otra vez.'; });
      }, function () { msg.textContent = 'Active la ubicación (GPS) del celular e intente otra vez.'; },
      { enableHighAccuracy: true, maximumAge: 0, timeout: 20000 });
    });
  }
})();
