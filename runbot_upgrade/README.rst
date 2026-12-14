==============
Runbot Upgrade
==============

Herramientas del pipeline de actualización de versión en runbot. De a poco va a
reunir lo que hoy vive como código de steps en la configuración de runbot.

Características
===============

- **Base migrada en un release de GitHub**: ``build._upload_dump_to_release(repo, tag)``
  sube el ``logs/<dest>-upgraded.zip`` del build al release ``tag`` del repo
  (``owner/name``), lo crea si no existe y borra los assets de builds anteriores.
  Usa el token del remote de ese repo en runbot, que nunca va al log. Se llama
  desde el código python de un step::

      build._upload_dump_to_release('ingadhoc/odoo-upgrade', 'base-20.0')

  Si GitHub rechaza la subida, lo anota en el log del build como ``INFO`` y
  devuelve ``False``: no cambia el resultado del build, porque un ``WARNING`` lo
  pasaría a *warn* y la Fase B solo toma builds verdes. Si el token no puede
  escribir en el repo, el mensaje lo dice. Si la subida anda pero no se pueden
  borrar los assets anteriores, también lo anota y devuelve ``True``.

- **Turno de upgrade.odoo.com**: upgrade.odoo.com atiende un pedido a la vez y uno
  nuevo archiva el que está en curso. Las Fases A esperan en una cola, en el step
  ``wait-odoo-turno``: primero va el build que está en ``send-db-to-upgrade`` o en
  ``get-db-from-odoo`` y después los que esperan, por orden de llegada al step.
  El step queda así:

  - Código python: ``docker_params = build._odoo_turn_docker_params(log_path)``.
    El container espera sin ocupar un worker de runbot y pregunta a la ruta
    pública ``/runbot/upgrade/odoo_turn/<build_id>`` cada 2 min.
  - Código python de resultado:
    ``return_value = build._odoo_turn_results(log_path)``.
  - Marcado *Break after this step if build is ko*.

  El build corta, queda en ko y no manda nada si espera 1 h, o apenas llega si los
  que están antes no terminan en esa hora (se estima un pase en 20 min). El mensaje
  del corte dice que se relance más tarde.

Créditos
========

**Adhoc SA** - www.adhoc.com.ar
