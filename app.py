# -*- coding: utf-8 -*-
from flask import Flask, render_template, request, redirect, url_for, flash, session
from apscheduler.schedulers.background import BackgroundScheduler
import sqlite3
import os
import hashlib
import re
from datetime import datetime, timedelta
from functools import wraps

# Módulos para el envío SMTP nativo con soporte UTF-8 e imágenes
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.image import MIMEImage
from email.header import Header

# Configuración de rutas dinámica para la base de datos en tu carpeta api
DIRECTORIO_BASE = os.path.dirname(os.path.abspath(__file__))
RUTA_BD = os.path.join(DIRECTORIO_BASE, 'sistema_salud.db')

app = Flask(__name__)
app.secret_key = 'clave_secreta_asistente_personal_permanente'

# ============================================
# CONFIGURACIÓN NATIVA DE CORREO (SMTP)
# ============================================
MAIL_SERVER = 'smtp.gmail.com'
MAIL_PORT = 587
MAIL_USERNAME = 'victoryaconamg@gmail.com'
MAIL_PASSWORD = 'vvkjeqsuzqgqeubh'

# ============================================
# FUNCIONES Y CONFIGURACIÓN DE BASE DE DATOS
# ============================================

def obtener_conexion():
    """Abre la conexión con SQLite y activa las llaves foráneas."""
    conexion = sqlite3.connect(RUTA_BD)
    conexion.execute("PRAGMA foreign_keys = ON;")
    conexion.row_factory = sqlite3.Row
    return conexion

def inicializar_base_datos():
    """Crea las tablas necesarias si no existen al arrancar la app."""
    conexion = obtener_conexion()
    cursor = conexion.cursor()
    
    # Tabla 1: Usuarios administradores
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS usuarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre_usuario TEXT UNIQUE NOT NULL,
            correo TEXT UNIQUE NOT NULL,
            contrasena TEXT NOT NULL
        )''')
    
    # Tabla 2: Familiares registrados
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS familiares (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre TEXT NOT NULL,
            relacion TEXT NOT NULL,
            correo TEXT NOT NULL DEFAULT '',
            id_usuario INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (id_usuario) REFERENCES usuarios(id) ON DELETE CASCADE
        )''')

    # Validación para asegurar las columnas correo e id_usuario en la tabla familiares
    cursor.execute("PRAGMA table_info(familiares)")
    columnas = [fila[1] for fila in cursor.fetchall()]
    if 'correo' not in columnas:
        cursor.execute('ALTER TABLE familiares ADD COLUMN correo TEXT NOT NULL DEFAULT ""')
        columnas.append('correo')
    if 'id_usuario' not in columnas:
        cursor.execute('ALTER TABLE familiares ADD COLUMN id_usuario INTEGER NOT NULL DEFAULT 0')
    
    # Tabla 3: Actividades asignadas
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS actividades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            id_familiar INTEGER NOT NULL,
            descripcion TEXT NOT NULL,
            horario TEXT NOT NULL,
            FOREIGN KEY (id_familiar) REFERENCES familiares(id) ON DELETE CASCADE
        )''')
    
    conexion.commit()
    conexion.close()

# Aseguramos que las tablas existan cuando se carga la aplicación.
inicializar_base_datos()

def encriptar_contrasena(password):
    """Cifra la contraseña usando SHA256 por seguridad."""
    return hashlib.sha256(password.encode()).hexdigest()

def obtener_usuario_actual():
    usuario_id = session.get('usuario_id')
    if usuario_id is None:
        return None
    conexion = obtener_conexion()
    cursor = conexion.cursor()
    cursor.execute('SELECT * FROM usuarios WHERE id = ?', (usuario_id,))
    usuario = cursor.fetchone()
    conexion.close()
    return usuario

def login_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if 'usuario_id' not in session:
            flash('Debes iniciar sesión para acceder a esta página.', 'danger')
            return redirect(url_for('vista_login'))
        return func(*args, **kwargs)
    return wrapper

def parse_horario_proximo(horario_texto):
    """Intenta convertir el texto de horario en un datetime próximo."""
    if not horario_texto:
        return None

    texto = horario_texto.strip()
    fecha = None
    hora = None

    # Detecta fechas en formatos YYYY-MM-DD o DD/MM/YYYY
    match = re.search(r'(\d{4}-\d{2}-\d{2})', texto)
    if match:
        try:
            fecha = datetime.strptime(match.group(1), '%Y-%m-%d').date()
        except ValueError:
            fecha = None
    if fecha is None:
        match = re.search(r'(\d{2}/\d{2}/\d{4})', texto)
        if match:
            try:
                fecha = datetime.strptime(match.group(1), '%d/%m/%Y').date()
            except ValueError:
                fecha = None

    # Detecta hora en formatos 08:00 AM / 20:30
    match = re.search(r'(\d{1,2}:\d{2}\s?[APMapm]{2})', texto)
    if not match:
        match = re.search(r'(\d{1,2}:\d{2})', texto)
    if match:
        hora_text = match.group(1).strip()
        if re.search(r'[APMapm]', hora_text):
            try:
                hora = datetime.strptime(hora_text.upper(), '%I:%M %p').time()
            except ValueError:
                hora = None
        else:
            try:
                hora = datetime.strptime(hora_text, '%H:%M').time()
            except ValueError:
                hora = None

    if fecha is None and hora is None:
        return None

    ahora = datetime.now()
    if fecha is not None and hora is not None:
        return datetime.combine(fecha, hora)
    if fecha is not None:
        return datetime.combine(fecha, datetime.min.time())
    if hora is not None:
        posible = datetime.combine(ahora.date(), hora)
        if posible < ahora:
            posible = posible + timedelta(days=1)
        return posible

    return None

# ============================================
# MOTOR SMTP NATIVO PARA CONTROL DE ALERTAS
# ============================================

def enviar_correo_nativo(destinatario, nombre_familiar, descripcion_actividad, horario_texto):
    """Despacha correos utilizando el cliente SMTP nativo con soporte estructurado HTML y UTF-8."""
    try:
        msg_root = MIMEMultipart('related')
        msg_root['From'] = MAIL_USERNAME
        msg_root['To'] = str(destinatario).strip()
        msg_root['Subject'] = Header(f"⏰ Recordatorio: {descripcion_actividad}", 'utf-8')
        msg_root.preamble = 'This is a multi-part message in MIME format.'

        msg_alternative = MIMEMultipart('alternative')
        msg_root.attach(msg_alternative)

        # Respaldo en texto plano
        cuerpo_plano = (
            f"Hola {nombre_familiar},\n\n"
            f"Tienes una actividad programada:\n"
            f"📌 Tarea: {descripcion_actividad}\n"
            f"⏰ Horario: {horario_texto}\n\n"
            f"¡Gracias por usar nuestro asistente!"
        )
        msg_text = MIMEText(cuerpo_plano, 'plain', 'utf-8')
        msg_alternative.attach(msg_text)

        # Diseño HTML del mensaje
        html_body = '<html><body style="font-family: Arial, Helvetica, sans-serif; color: #333;">'
        html_body += '<div style="font-size: 16px; line-height: 1.6; max-width: 600px; border: 1px solid #e1e8ed; padding: 20px; border-radius: 8px;">'
        html_body += f'<h3 style="color: #2c3e50;">Hola {nombre_familiar},</h3>'
        html_body += '<p>Este es un recordatorio automático sobre tu siguiente actividad planificada:</p>'
        html_body += '<div style="background-color: #f5f8fa; padding: 15px; border-left: 4px solid #3498db; margin: 15px 0;">'
        html_body += f'<strong>📌 Tarea:</strong> {descripcion_actividad}<br>'
        html_body += f'<strong>⏰ Horario:</strong> {horario_texto}'
        html_body += '</div>'
        html_body += '<div style="margin-top: 25px; border-top: 1px solid #eee; padding-top: 15px;">'
        html_body += '<span style="font-size: 13px; color: #777;">¡Gracias por usar el sistema de recordatorios automatizados!</span>'
        html_body += '</div>'
        html_body += '<div style="margin-top: 12px;">'
        html_body += '<img src="cid:logo_image" alt="Logo App" style="max-width: 100px; height: auto; display: inline-block;"/>'
        html_body += '</div>'
        html_body += '</div>'
        html_body += '</body></html>'

        msg_html = MIMEText(html_body, 'html', 'utf-8')
        msg_alternative.attach(msg_html)

        # Inserción dinámica del archivo de logo si existe (usa `logo_image.png` en static/img)
        logo_path = os.path.join(DIRECTORIO_BASE, 'static', 'img', 'logo_image.png')
        if os.path.exists(logo_path):
            with open(logo_path, 'rb') as logo_file:
                logo_image = MIMEImage(logo_file.read())
                logo_image.add_header('Content-ID', '<logo_image>')
                logo_image.add_header('Content-Disposition', 'inline', filename='logo_image.png')
                msg_root.attach(logo_image)

        # Conexión directa con los servidores de Google
        server = smtplib.SMTP(MAIL_SERVER, MAIL_PORT, local_hostname='localhost')
        server.ehlo()
        server.starttls()
        server.ehlo()

        user_seguro = str(MAIL_USERNAME).strip()
        pass_segura = str(MAIL_PASSWORD).strip()

        server.login(user_seguro, pass_segura)
        server.sendmail(user_seguro, str(destinatario).strip(), msg_root.as_string())
        server.quit()
        return True
    except Exception as e:
        print(f"❌ ERROR EN EL SERVIDOR SMTP NATIVO: {e}")
        return False

# ============================================
# SISTEMA DE ALERTAS Y TAREAS AUTOMÁTICAS
# ============================================

def revisar_y_enviar_alertas():
    """Revisa cada minuto si hay actividades programadas para el momento actual."""
    with app.app_context():
        conexion = obtener_conexion()
        cursor = conexion.cursor()
        
        cursor.execute('''
            SELECT a.id, a.descripcion, a.horario, f.nombre, f.correo 
            FROM actividades a
            JOIN familiares f ON a.id_familiar = f.id
        ''')
        
        actividades = cursor.fetchall()
        ahora = datetime.now()
        
        for act in actividades:
            proximo_horario = parse_horario_proximo(act['horario'])
            
            if proximo_horario:
                diferencia = abs((proximo_horario - ahora).total_seconds())
                
                if diferencia <= 60:
                    # Invocación de la nueva rutina nativa segura
                    exito = enviar_correo_nativo(
                        destinatario=act['correo'],
                        nombre_familiar=act['nombre'],
                        descripcion_actividad=act['descripcion'],
                        horario_texto=act['horario']
                    )
                    if exito:
                        print(f"✅ [SMTP NATIVO] Correo enviado exitosamente a {act['correo']}")
                        
        eliminar_actividades_pasadas(conexion)
        conexion.close()

def eliminar_actividades_pasadas(conexion):
    cursor = conexion.cursor()
    cursor.execute('SELECT id, horario FROM actividades')
    ahora = datetime.now()
    expiradas = []
    for fila in cursor.fetchall():
        proximo = parse_horario_proximo(fila['horario'])
        if proximo and proximo < (ahora - timedelta(minutes=2)):
            expiradas.append((fila['id'],))
    if expiradas:
        cursor.executemany('DELETE FROM actividades WHERE id = ?', expiradas)
        conexion.commit()

# Planificador en segundo plano (se crea aquí, se arranca solo en el proceso principal)
scheduler = BackgroundScheduler(daemon=True)

# ============================================
# RUTAS DEL SISTEMA (BACKEND)
# ============================================

@app.route('/')
def vista_login():
    if session.get('usuario_id'):
        return redirect(url_for('vista_panel'))
    return render_template('login.html')

@app.route('/login', methods=['POST'])
def procesar_login():
    usuario = request.form.get('usuario', '').strip()
    contrasena = request.form.get('contrasena', '').strip()
    
    pass_encriptada = encriptar_contrasena(contrasena)
    
    conexion = obtener_conexion()
    cursor = conexion.cursor()
    cursor.execute('''
        SELECT * FROM usuarios 
        WHERE (nombre_usuario = ? OR correo = ?) AND contrasena = ?
    ''', (usuario, usuario, pass_encriptada))
    
    cuenta = cursor.fetchone()
    conexion.close()
    
    if cuenta:
        session.clear()
        session['usuario_id'] = cuenta['id']
        session['usuario_nombre'] = cuenta['nombre_usuario']
        return redirect(url_for('vista_panel', seccion='dashboard'))

    flash('Usuario o contraseña incorrectos.', 'danger')
    return redirect(url_for('vista_login'))

@app.route('/logout')
def logout():
    session.clear()
    flash('Sesión cerrada correctamente.', 'success')
    return redirect(url_for('vista_login'))

@app.route('/registro', methods=['GET', 'POST'])
def vista_registro():
    if request.method == 'POST':
        usuario = request.form.get('usuario', '').strip()
        correo = request.form.get('correo', '').strip()
        contrasena = request.form.get('contrasena', '').strip()
        
        pass_encriptada = encriptar_contrasena(contrasena)
        
        try:
            conexion = obtener_conexion()
            cursor = conexion.cursor()
            cursor.execute('''
                INSERT INTO usuarios (nombre_usuario, correo, contrasena) 
                VALUES (?, ?, ?)
            ''', (usuario, correo, pass_encriptada))
            conexion.commit()
            conexion.close()
            return redirect(url_for('vista_login'))
        except sqlite3.IntegrityError:
            return redirect(url_for('vista_registro'))
            
    return render_template('registro.html')

@app.route('/panel')
@login_required
def vista_panel():
    seccion = request.args.get('seccion', 'dashboard')
    usuario_id = session['usuario_id']
    
    conexion = obtener_conexion()
    cursor = conexion.cursor()
    
    cursor.execute('SELECT * FROM familiares WHERE id_usuario = ?', (usuario_id,))
    lista_familiares = [dict(fila) for fila in cursor.fetchall()]

    cursor.execute('''
        SELECT a.id, a.descripcion, a.horario, f.id AS familiar_id, f.nombre, f.relacion 
        FROM actividades a
        JOIN familiares f ON a.id_familiar = f.id
        WHERE f.id_usuario = ?
    ''', (usuario_id,))
    lista_actividades = [dict(fila) for fila in cursor.fetchall()]
    conexion.close()
    
    actividades_adaptadas = []
    ahora = datetime.now()
    for a in lista_actividades:
        proximidad = parse_horario_proximo(a['horario'])
        actividades_adaptadas.append({
            'id': a['id'],
            'familiar_id': a['familiar_id'],
            'familiar': f"{a['nombre']} ({a['relacion']})",
            'descripcion': a['descripcion'],
            'horario': a['horario'],
            'proximo': proximidad,
            'proximo_iso': proximidad.isoformat() if proximidad else '' ,
            'proximo_date': (proximidad.date().isoformat() if proximidad else '')
        })
    
    actividades_proximas = [a for a in actividades_adaptadas if a['proximo'] and a['proximo'] >= ahora]
    actividades_proximas = sorted(actividades_proximas, key=lambda x: x['proximo'])[:5]
    actividades_fechas = sorted(list({a['proximo_date'] for a in actividades_adaptadas if a.get('proximo_date')}))
    
    return render_template('panel.html', 
                           seccion=seccion, 
                           familiares=lista_familiares,  
                           actividades=actividades_adaptadas,
                           actividades_proximas=actividades_proximas,
                           actividades_fechas=actividades_fechas)

@app.route('/guardar_familiar', methods=['POST'])
@login_required
def guardar_familiar():
    nombre = request.form.get('nombre', '').strip()
    relacion = request.form.get('relacion', '').strip()
    correo = request.form.get('correo', '').strip()
    usuario_id = session['usuario_id']
    
    if nombre and relacion and correo:
        conexion = obtener_conexion()
        cursor = conexion.cursor()
        cursor.execute('INSERT INTO familiares (nombre, relacion, correo, id_usuario) VALUES (?, ?, ?, ?)', (nombre, relacion, correo, usuario_id))
        conexion.commit()
        conexion.close()
        flash('Familiar registrado correctamente.', 'success')
    else:
        flash('Por favor completa todos los campos requeridos.', 'danger')
        return redirect(url_for('vista_panel', seccion='registrar_familiar'))
        
    return redirect(url_for('vista_panel', seccion='consultar'))

@app.route('/guardar_actividad', methods=['POST'])
@login_required
def guardar_actividad():
    familiar_id = request.form.get('familiar_idx')
    descripcion = request.form.get('actividad', '').strip()
    tiempo = request.form.get('tiempo', '').strip()
    hora = request.form.get('hora', '').strip()
    usuario_id = session['usuario_id']

    if familiar_id and descripcion and (tiempo or hora):
        horario_texto = f"{tiempo} | {hora}".strip(" |")
        conexion = obtener_conexion()
        cursor = conexion.cursor()
        cursor.execute('SELECT id FROM familiares WHERE id = ? AND id_usuario = ?', (int(familiar_id), usuario_id))
        familiar = cursor.fetchone()
        if not familiar:
            conexion.close()
            flash('El familiar seleccionado no es válido.', 'danger')
            return redirect(url_for('vista_panel', seccion='registrar_actividad'))

        cursor.execute('''
            INSERT INTO actividades (id_familiar, descripcion, horario) 
            VALUES (?, ?, ?)
        ''', (int(familiar_id), descripcion, horario_texto))
        conexion.commit()
        conexion.close()
        flash('Actividad registrada correctamente.', 'success')
    else:
        flash('Por favor completa todos los datos de la actividad.', 'danger')
        return redirect(url_for('vista_panel', seccion='registrar_actividad'))
        
    return redirect(url_for('vista_panel', seccion='consultar'))

@app.route('/eliminar_actividad/<int:actividad_id>', methods=['POST'])
@login_required
def eliminar_actividad(actividad_id):
    usuario_id = session['usuario_id']
    conexion = obtener_conexion()
    cursor = conexion.cursor()
    cursor.execute('''
        DELETE FROM actividades 
        WHERE id = ? AND id_familiar IN (SELECT id FROM familiares WHERE id_usuario = ?)
    ''', (actividad_id, usuario_id))
    conexion.commit()
    conexion.close()
    flash('Actividad eliminada correctamente.', 'success')
    return redirect(url_for('vista_panel', seccion='consultar'))

@app.route('/eliminar_familiar/<int:familiar_id>', methods=['POST'])
@login_required
def eliminar_familiar(familiar_id):
    usuario_id = session['usuario_id']
    conexion = obtener_conexion()
    cursor = conexion.cursor()
    cursor.execute('DELETE FROM familiares WHERE id = ? AND id_usuario = ?', (familiar_id, usuario_id))
    conexion.commit()
    conexion.close()
    flash('Familiar eliminado correctamente.', 'success')
    return redirect(url_for('vista_panel', seccion='consultar'))

if __name__ == '__main__':
    inicializar_base_datos()
    # Arrancar el scheduler sólo en el proceso principal para evitar envíos duplicados
    # El reloader de Flask (debug mode) importa el módulo dos veces; WERKZEUG_RUN_MAIN=='true' en el proceso hijo.
    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true' or not app.debug:
        scheduler.add_job(revisar_y_enviar_alertas, 'interval', minutes=1)
        scheduler.start()

    app.run(debug=True, port=5000)
