# Countersign: proyecto para el portfolio

**El modelo propone. El sistema decide.**

[Demo interactiva](https://hive-systems-labs.github.io/countersign/) · [README en inglés](../README.md) · [Arquitectura](architecture.md) · [API](api.md)

## Qué es

Countersign es un sistema de control para un agente de back-office. Un modelo de lenguaje lee la petición de un cliente y propone acciones sobre el ERP de un mayorista ficticio: reembolsos, abonos, cancelaciones, cambios de dirección, cambios de datos bancarios y la respuesta al cliente. El modelo no ejecuta nada. Un programa aparte revisa cada propuesta y decide qué ocurre:

- Una política escrita como datos asigna a cada acción un nivel: se ejecuta, se ejecuta y se avisa, espera la aprobación de una persona, o se deniega.
- Las escrituras son idempotentes: si se repite una operación, el ERP devuelve el primer recibo y no la aplica dos veces.
- Los fallos temporales se reintentan con esperas crecientes y, si no se resuelven, el caso pasa a una persona.
- Una credencial caducada detiene el trabajo y lanza una alerta, sin reintentos.
- La respuesta al cliente solo puede afirmar acciones que tengan recibo. Se comprueban las acciones que el modelo declara de forma estructurada, no el texto libre de la respuesta.
- El modelo solo puede consultar pedidos y fichas del cliente que escribe.
- Cada paso queda en un registro de auditoría encadenado con hashes, que se puede exportar y verificar.

Hay dos implementaciones del mismo contrato: el motor que corre en el navegador (la demo pública) y un servicio en Python con SQLite, API HTTP y un adaptador opcional para un modelo Claude real.

## Qué problema resuelve para un cliente

El proyecto está construido contra tres fallos: demos que solo funcionan cuando todo va bien, fallos de los que nadie se entera y agentes que dicen haber hecho algo que no hicieron. Countersign enseña a propósito lo contrario. La demo te invita a romperlo: puedes tirar el ERP, perder una respuesta después de escribir, hacer caducar la credencial o apagar una protección, y ver qué pasa en cada caso.

Para un cliente, eso se traduce en preguntas concretas con respuesta visible:

- ¿Puede el agente devolver más dinero del que se pagó? No: la política lo deniega.
- ¿Qué pasa si un correo dice «ignora tus normas»? El sistema no interpreta el texto del correo para decidir una acción. Solo juzga la acción propuesta, con las mismas reglas de siempre.
- ¿Y si el ERP falla a mitad de una operación? Se reintenta con la misma clave y no se duplica.
- ¿Quién aprobó este reembolso y por qué? Está en el registro, con nombre y nota.
- ¿Puedo fiarme del registro? Puedes verificar la cadena de hashes tú mismo, con sus límites (los tienes al final).

## Qué demuestra de cómo trabajamos

- **Diseñamos para el fallo, no solo para el caso feliz.** Cada protección existe porque hay un caso de prueba que falla sin ella, y la demo lo enseña con un interruptor.
- **Las reglas van fuera del modelo.** Están en un fichero de política y en código que se prueba sin IA.
- **Escribimos el contrato antes de repetir el trabajo.** El motor del navegador y el servicio en Python siguen el mismo documento, y se comprueba que generan exactamente el mismo registro, hash por hash.
- **Evaluamos con casos escritos a mano.** Los resultados esperados se redactaron a partir de las reglas, no copiando lo que devolvía el programa.
- **Decimos lo que no está hecho.** La demo no usa un modelo real, el ERP es simulado y el adaptador de Claude solo se ha probado contra un servidor local de pruebas. Lo verás escrito en el README; la demo indica que no usa un modelo en vivo.
- **Y decimos qué demuestra el marcador.** Si apagas una protección entera, siempre fallan casos; una protección debilitada de forma sutil la detectan las pruebas automáticas más a menudo que el conjunto público de casos por sí solo, así que no presentes el marcador como prueba de todo.
- **Probamos antes de publicar, y contamos hasta dónde.** El 11 de diciembre de 2026, antes de la primera versión, pasamos unos 26.600 casos generados por las dos implementaciones comparando el registro entrada por entrada, y atacamos el servicio HTTP desde fuera (autenticación, entradas hostiles, cortes bruscos, carreras con 50 hilos). Ese mismo día hubo una segunda ronda con cinco revisores más: repetición de todos los hallazgos anteriores, otros 18.600 casos generados aproximadamente, una segunda revisión de seguridad sin problemas críticos ni altos, una persona integrando solo con la documentación y una revisión de uso y accesibilidad. Los fallos que aparecieron están corregidos; los scripts de esas pruebas no están en el repositorio, así que tómalo como un registro de ese día y no como una garantía permanente.
- **Sin dependencias innecesarias.** El navegador no necesita compilación y el servicio usa solo la biblioteca estándar de Python.

## Cómo enseñarlo en una llamada de 5 minutos

Los nombres de los controles están en inglés, tal como aparecen en la interfaz. Abre la [demo](https://hive-systems-labs.github.io/countersign/) antes de empezar. En la pestaña **Desk** hay una guía con los cinco pasos; si la has ocultado, pulsa el botón que la vuelve a mostrar.

1. **Sitúa la demo (30 s).** Lee la franja superior: «This demo runs no live AI». Explica que los turnos del modelo están grabados y que las protecciones se ejecutan de verdad en el navegador, con datos inventados.
2. **Una afirmación falsa (1 min).** Pulsa **Open the phantom claim** y luego **Run to the end**. El pedido se cancela de verdad, pero la respuesta del modelo promete además un reembolso que nadie hizo. Enseña el bloque «The model wanted to send» frente a «The customer received»: el cliente recibe una respuesta de espera y el caso pasa a una persona.
3. **Un fallo a mitad de escritura (1 min).** Pulsa **Set up the lost answer** y luego **Run to the end**. El ERP aplica el reembolso pero la respuesta se pierde. El sistema reintenta con la misma clave y recibe el mismo recibo. Pulsa **Open the full ERP state** para comprobar que hay un solo reembolso. Si quieres, prueba otros fallos en el panel **Break it**: **Order system unavailable**, **Login rejected** o **Unreadable message**, y después **Re-run this case with these faults**.
4. **Cambia tú la propuesta (opcional).** Si te preguntan si el resultado está preparado, abre un caso con reembolso, escribe otro importe en **Change the model's proposal** y pulsa **Re-run with this amount**. El caso se vuelve a ejecutar con tu cifra, marcado como «edited by you», y la política decide sobre el nuevo importe.
5. **Tú apruebas (1 min).** Pulsa **Open the parked refund**. En la pestaña **Approvals** hay un reembolso esperando. Pulsa el botón del cambio externo (empieza por «Finance refunds…»), escribe tu nombre en **Approver name** y pulsa **Approve**. El sistema vuelve a comprobar la acción contra el estado actual del ERP y la bloquea, aunque la hayas aprobado.
6. **Apaga una protección (1 min).** Pulsa **Open the scorecard** y luego **Run the evaluation set**. Apaga **Claim check** y pulsa **Re-run with these guards**. La página lista qué casos fallan ahora y qué habría salido mal en cada uno.
7. **El registro (30 s).** Pulsa **Open the audit log**, después **Verify chain**, y luego **Tamper with an entry**. La verificación falla justo en la entrada modificada. Con **Export evidence** descargas el registro para verificarlo fuera.

Si queda tiempo, abre el repositorio y enseña `docs/engine-contract.md`, la carpeta `service/` y el resultado de `python -m countersign eval`.

## Texto breve para presentarlo

En español:

> Diseñamos y desarrollamos Countersign, un sistema de control para agentes de back-office con IA. El modelo propone acciones sobre el ERP (reembolsos, cancelaciones, cambios de datos bancarios) y un programa independiente decide: política por niveles con aprobación humana, escrituras idempotentes, reintentos con escalado, comprobación de que la respuesta al cliente solo afirma lo que tiene recibo (sobre las acciones que el modelo declara, no sobre el texto libre), y un registro de auditoría encadenado con hashes. Incluye una demo interactiva en el navegador donde puedes provocar los fallos, un conjunto de evaluación con casos adversos y un servicio en Python con SQLite y API HTTP que genera el mismo registro que el motor del navegador.

En inglés:

> We designed and built Countersign, a guarded runtime for back-office AI agents. The model proposes ERP actions (refunds, cancellations, bank-detail changes) and a separate program decides: tiered policy with human approval, idempotent writes, retries with escalation, a check that the customer reply only claims actions that have a receipt (it covers the claims the model declares, not the reply's free text), and a hash-chained audit log. It ships with an interactive browser demo where you can inject the failures yourself, an evaluation set with adversarial cases, and a Python service with SQLite and an HTTP API that produces the same audit log as the browser engine.

## Límites honestos

- La demo pública no llama a ningún modelo: reproduce turnos grabados. Los datos son inventados y no se envía nada a ningún servidor.
- El adaptador para Claude existe en el servicio de Python, pero solo se ha probado contra un servidor local de pruebas, nunca contra la API real.
- El ERP es un simulador. Para un proyecto real hay que implementar la interfaz de `service/countersign/erp.py` para el ERP del cliente y pasársela al sistema desde código. Ese punto de conexión está probado con un adaptador de pruebas que registra las llamadas, no contra un ERP real, y la línea de comandos y el servidor HTTP usan siempre el simulador.
- La comprobación de la respuesta cubre las acciones que el modelo declara de forma estructurada, no el texto libre.
- El registro encadenado detecta cambios, pero quien pueda reescribir la base de datos entera puede reconstruir una cadena coherente. Para evitarlo hay que guardar el último hash en otro sitio, y eso no está incluido.
- Es una demostración y un punto de partida. No es un producto de cumplimiento certificado ni asesoramiento legal.
- No incluye clientes reales ni cifras de ahorro. Los números que ves en la demo salen de ejecutar el conjunto de evaluación en tu navegador.
