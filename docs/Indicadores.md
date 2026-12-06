# Indicadores
Se manejan cuatro indicadores principales en el Dashboard:

	1. Cantidad de citas
	2. Tasa de ausentismo
	3. Tasa de cancelación
	4. Anticipación promedio

### Aspectos importantes:
- El dashboard muestra la fecha y hora de la última carga completada. Esta información le permite al usuario conocer la vigencia de los datos consultados. 
- Cuando un indicador no tenga registros válidos para realizar el cálculo, el gráfico mostrará **Sin datos** en lugar de cero para evitar interpretaciones incorrectas.

 ## 1. Cantidad de citas
Se trata de un **gráfico de barras** que permite comparar la cantidad de citas por estado (reservadas, atendidas, ausentes y canceladas) entre períodos. Se tomó la decisión de dividir estos lapsos en meses. Por lo tanto, la representación sería la siguiente:
-   Eje X: período (mes).
-   Eje Y: cantidad de citas.
-   Color: estado.

Una de sus limitaciones es que solo llega a reflejar las citas cargadas en el Data Warehouse al momento de la última actualización. Por lo tanto, su validez depende del momento en que se realizó la extracción de los datos.

 ## 2. Tasa de ausentismo
La tasa de ausentismo se calcula dividiendo las ausentes entre la suma de atendidas y ausentes. Se representa como un **Big Number de tipo porcentaje**.

Una limitación de este indicador es que si no existen citas en estado atendido o ausente para un período, el resultado se muestra como **Sin datos**. Esta denominación puede ser díficil de interpretar sin el conocimiento total de cómo se trabajan los indicadores, o puede ser confundido con una tasa de ausentismo equivalente a 0.0%.
 ## 3. Tasa de cancelación
La tasa de cancelación divide las canceladas entre la suma de reservadas, atendidas, ausentes y canceladas. Se excluyen los registros cuyo estado final es reprogramada. Se representa como un **Big Number de tipo porcentaje**.

Una limitación de este indicador es que si no existen citas en estado reservada, atendida, ausente o cancelada para un período, el resultado se muestra como **Sin datos**. Esta denominación puede ser díficil de interpretar sin el conocimiento total de cómo se trabajan los indicadores, o puede ser confundido con una tasa de ausentismo equivalente a 0.0%.

 ## 4. Anticipación promedio
La anticipación promedio de las reservas se calcula a partir de la diferencia en horas entre creación y atención programada, sobre citas no reprogramadas. Para una nueva cita originada por reprogramación se usa su propia fecha de creación. Se representa como un **Big Number de tipo horas**.

La limitación de este indicador es que al tratar de forma distinta a las citas reprogramadas, el promedio obtenido puede ser engañoso. No hay división entre citas programadas normalmente y citas reprogramadas, por lo tanto el promedio final no clarifica del todo de donde viene el resultado.

## 5. Filtros globales
Para todos los indicadores anteriores, se incluyen los siguientes filtros globales.

**1. Clínica**

El primer filtro permite limitar los resultados a una clínica específica, todos los indicadores y gráficos del dashboard muestran únicamente las citas asociadas a esta ubicación.

**2. Período de atención**

Este tiene la capacidad de filtrar por un período específico, en este caso, se implementa como un mes de un año concreto.

**3. Profesional**

Permite limitar el análisis a un profesional específico. Para aplicarlo debe escribir el nombre completo del profesional a consultar. 

**4. Servicio**

Permite analizar la información de un servicio específico. Al aplicarlo, los indicadores y visualizaciones se recalculan considerando únicamente las citas correspondientes al servicio seleccionado.
